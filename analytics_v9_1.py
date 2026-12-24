"""
FlatLine Pro v9.1 — Portfolio Risk Guard & Rule-Diff Arb Auditor
Zero-key endpoints for:
  - GET  /ops/risk-check   (enforces 5% single / 20% daily bankroll caps + same-event correlation check)
  - POST /ops/arb-audit    (batch-checks pairs with v8.10 settlement-rule diff + maker-vs-taker fee math)
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any

import httpx
from fastapi import APIRouter, Body, Query

from rules_diff_v8_10 import _analyze_diff, _fetch_kalshi, _fetch_poly

router = APIRouter(tags=["flatline-v9-1-analytics"])

HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.11"}

_ANALYTICS_CLIENT: httpx.AsyncClient | None = None
_ANALYTICS_LIMITS = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=30.0)


def _get_analytics_client() -> httpx.AsyncClient:
    global _ANALYTICS_CLIENT
    if _ANALYTICS_CLIENT is None or _ANALYTICS_CLIENT.is_closed:
        _ANALYTICS_CLIENT = httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, limits=_ANALYTICS_LIMITS)
    return _ANALYTICS_CLIENT


def _kalshi_taker_fee(contracts: int, price: float) -> float:
    return math.ceil(0.07 * contracts * price * (1.0 - price) * 100.0) / 100.0


def _poly_taker_fee(contracts: int, price: float, rebate_active: bool = True) -> float:
    base = 0.0695 * contracts * price * (1.0 - price)
    return base * 0.3 if rebate_active else base


def _event_prefix(ticker: str) -> str:
    parts = ticker.strip().upper().split("-")
    return "-".join(parts[:2]) if len(parts) >= 2 else ticker.strip().upper()


@router.get("/ops/risk-check")
async def ops_risk_check(
    bankroll_usd: float = Query(1000.0, ge=50.0, le=1_000_000.0),
    stakes: str = Query(..., description="Comma-separated ticker:usd pairs, e.g. KXNBA-MIA:12,KXBTC:8"),
    single_cap_pct: float = Query(5.0, ge=0.5, le=25.0),
    daily_cap_pct: float = Query(20.0, ge=2.0, le=100.0),
) -> dict[str, Any]:
    """Check pending paper/live card stakes against bankroll caps and correlation."""
    single_cap = round(bankroll_usd * (single_cap_pct / 100.0), 2)
    daily_cap = round(bankroll_usd * (daily_cap_pct / 100.0), 2)
    positions: list[dict[str, Any]] = []
    by_event: dict[str, float] = {}
    warnings: list[str] = []
    total_staked = 0.0

    for raw in stakes.split(","):
        raw = raw.strip()
        if not raw or ":" not in raw:
            continue
        tk, amt_s = raw.rsplit(":", 1)
        tk = tk.strip().upper()
        try:
            amt = float(amt_s.strip())
        except ValueError:
            continue
        total_staked += amt
        over_single = amt > single_cap
        if over_single:
            warnings.append(f"{tk} stake ${amt:.2f} exceeds {single_cap_pct}% single cap (${single_cap:.2f})")
        ev_key = _event_prefix(tk)
        by_event[ev_key] = by_event.get(ev_key, 0.0) + amt
        positions.append({
            "ticker": tk,
            "event_group": ev_key,
            "stake_usd": round(amt, 2),
            "pct_of_bankroll": round((amt / bankroll_usd) * 100.0, 2),
            "over_single_cap": over_single,
        })

    for ev_key, ev_amt in by_event.items():
        if ev_amt > single_cap * 1.5 and sum(1 for p in positions if p["event_group"] == ev_key) > 1:
            warnings.append(f"Correlated exposure on {ev_key}: ${ev_amt:.2f} across multiple positions")

    over_daily = total_staked > daily_cap
    if over_daily:
        warnings.append(f"Total card ${total_staked:.2f} exceeds {daily_cap_pct}% daily cap (${daily_cap:.2f})")

    return {
        "ok": len(warnings) == 0,
        "status": "PASS" if len(warnings) == 0 else "WARN",
        "bankroll_usd": round(bankroll_usd, 2),
        "total_staked_usd": round(total_staked, 2),
        "total_pct_of_bankroll": round((total_staked / bankroll_usd) * 100.0, 2),
        "single_cap_usd": single_cap,
        "daily_cap_usd": daily_cap,
        "over_daily_cap": over_daily,
        "warnings": warnings,
        "positions": positions,
        "timestamp": int(time.time()),
    }


from preflight_v9_2 import rebate_is_active

@router.post("/ops/arb-audit")
async def ops_arb_audit(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """
    Batch-audit candidate cross-venue pairs with:
      1) Settlement-rule diff (OT, tie/push, postponement, reference source, expiry window)
      2) Exact 2026 taker vs maker fee math (Kalshi ceil 7% + Poly US 0.0695 w/ auto-date 70% rebate)
    Body: {"pairs": [{"kalshi_ticker": "...", "polymarket_slug": "...", "kalshi_price_c": 50, "poly_price_c": 47, "contracts": 100}]}
    """
    pairs = (payload or {}).get("pairs") or []
    rebate_active = rebate_is_active((payload or {}).get("rebate_active"))
    if not isinstance(pairs, list) or not pairs:
        return {"count": 0, "audited": [], "timestamp": int(time.time())}

    async def _audit_one(client: httpx.AsyncClient, item: dict[str, Any]) -> dict[str, Any]:
        kt = str(item.get("kalshi_ticker") or "").strip().upper()
        ps = str(item.get("polymarket_slug") or "").strip()
        qty = max(1, int(item.get("contracts") or 100))
        kp = max(0.01, min(0.99, float(item.get("kalshi_price_c") or 50) / 100.0))
        pp = max(0.01, min(0.99, float(item.get("poly_price_c") or 48) / 100.0))

        cost = qty * (kp + pp)
        taker_fees = round(_kalshi_taker_fee(qty, kp) + _poly_taker_fee(qty, pp, rebate_active), 2)
        taker_net = round(qty - cost - taker_fees, 2)
        maker_net = round(qty - cost, 2)
        taker_roi = round((taker_net / cost) * 100.0, 2) if cost > 0 else 0.0
        maker_roi = round((maker_net / cost) * 100.0, 2) if cost > 0 else 0.0

        verdict = "INCOMPLETE"
        flags: list[dict[str, Any]] = []
        if kt and ps:
            kd, pd = await asyncio.gather(_fetch_kalshi(client, kt), _fetch_poly(client, ps))
            if kd.get("ok") and pd.get("ok"):
                verdict, flags = _analyze_diff(
                    kd["full_text"], pd["full_text"], kd.get("expiration_time"), pd.get("expiration_time")
                )
            else:
                flags = [{"dimension": "fetch", "severity": "WARN", "note": "Could not load both rulebooks"}]

        if verdict == "MISMATCH_RISK":
            rec = "SKIP_RULE_CONFLICT"
        elif taker_net > 0 and verdict == "COMPATIBLE":
            rec = "TAKER_OK"
        elif maker_net > 0 and verdict in ("COMPATIBLE", "REVIEW"):
            rec = "MAKER_PREFERRED"
        else:
            rec = "PASS_NO_EDGE"

        return {
            "kalshi_ticker": kt,
            "polymarket_slug": ps,
            "rule_verdict": verdict,
            "flag_count": len(flags),
            "flags": flags,
            "contracts": qty,
            "cost_usd": round(cost, 2),
            "taker_fees_usd": taker_fees,
            "taker_net_usd": taker_net,
            "taker_roi_pct": taker_roi,
            "maker_net_usd": maker_net,
            "maker_roi_pct": maker_roi,
            "exec_strategy": rec,
        }

    client = _get_analytics_client()
    audited = await asyncio.gather(*[_audit_one(client, p) for p in pairs[:10]])

    return {
        "count": len(audited),
        "rebate_active": rebate_active,
        "audited": list(audited),
        "timestamp": int(time.time()),
    }
