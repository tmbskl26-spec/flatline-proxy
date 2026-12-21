"""
FlatLine Pro v9.2 — Dual-Venue Book Walk, 1-Click Card Grader & Unified Preflight Gate
Zero-key endpoints for:
  - GET  /book/compare    (walks Kalshi v2 + Polymarket US orderbooks for VWAP fill, slippage & leg risk)
  - GET  /ops/grade-card  (grades active/settled paper cards directly from Kalshi results + alert flags)
  - POST /ops/preflight   (unified GO_TAKER / MAKER_ONLY / SKIP gate w/ UTC auto-date 2027-01-01 fee cliff)
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Body, Query

from rules_diff_v8_10 import _analyze_diff, _fetch_kalshi, _fetch_poly

router = APIRouter(tags=["flatline-v9-2-preflight"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
POLY_BASE = "https://gateway.polymarket.us/v1"
REBATE_END_UTC = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.12"}


def rebate_is_active(override: Any = None) -> bool:
    """Auto-derive Polymarket US 70% API taker rebate status from UTC date."""
    if override is not None:
        return bool(override)
    return datetime.now(timezone.utc) < REBATE_END_UTC


def _kalshi_taker_fee(contracts: int, price: float) -> float:
    return math.ceil(0.07 * contracts * price * (1.0 - price) * 100.0) / 100.0


def _poly_taker_fee(contracts: int, price: float, rebate_active: bool) -> float:
    base = 0.0695 * contracts * price * (1.0 - price)
    return base * 0.3 if rebate_active else base


def _walk_asks(asks: list[tuple[float, float]], target_qty: int) -> dict[str, Any]:
    """Walk ascending (price_cents, qty) levels for target_qty contracts."""
    if not asks:
        return {
            "top_ask_cents": None,
            "vwap_cents": None,
            "slippage_cents": None,
            "fillable_qty": 0.0,
            "fully_filled": False,
            "levels_used": 0,
        }
    asks_sorted = sorted((px, q) for px, q in asks if px > 0 and q > 0)
    if not asks_sorted:
        return {
            "top_ask_cents": None,
            "vwap_cents": None,
            "slippage_cents": None,
            "fillable_qty": 0.0,
            "fully_filled": False,
            "levels_used": 0,
        }
    top_px = asks_sorted[0][0]
    rem = float(target_qty)
    cost_c = 0.0
    filled = 0.0
    levels = 0
    for px, q in asks_sorted:
        take = min(rem, q)
        if take <= 0:
            break
        cost_c += take * px
        filled += take
        rem -= take
        levels += 1
        if rem <= 1e-9:
            break
    vwap = cost_c / filled if filled > 0 else top_px
    return {
        "top_ask_cents": round(top_px, 2),
        "vwap_cents": round(vwap, 2),
        "slippage_cents": round(max(0.0, vwap - top_px), 2),
        "fillable_qty": round(filled, 2),
        "fully_filled": rem <= 1e-9,
        "levels_used": levels,
    }


def _parse_kalshi_ob_to_yes_asks(ob_json: dict[str, Any]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Return (yes_asks, no_asks) as ascending (price_cents, qty) lists from Kalshi bids."""
    ob = ob_json.get("orderbook_fp") or ob_json.get("orderbook") or {}
    raw_yes = ob.get("yes_dollars") or ob.get("yes") or []
    raw_no = ob.get("no_dollars") or ob.get("no") or []

    def _cents(val: Any) -> float:
        x = float(val)
        return x * 100.0 if x <= 1.0 else x

    yes_asks: list[tuple[float, float]] = []
    no_asks: list[tuple[float, float]] = []
    for item in raw_no:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            c = _cents(item[0])
            q = float(item[1])
            if q > 0:
                yes_asks.append((round(100.0 - c, 2), q))
    for item in raw_yes:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            c = _cents(item[0])
            q = float(item[1])
            if q > 0:
                no_asks.append((round(100.0 - c, 2), q))
    return sorted(yes_asks), sorted(no_asks)


def _parse_poly_book_asks(book_json: dict[str, Any]) -> list[tuple[float, float]]:
    """Normalize Polymarket US /book response into ascending (price_cents, qty) asks."""
    raw_asks = (
        book_json.get("asks")
        or (book_json.get("marketData") or {}).get("offers")
        or (book_json.get("orderbook") or {}).get("asks")
        or []
    )
    out: list[tuple[float, float]] = []
    for lvl in raw_asks:
        try:
            if isinstance(lvl, dict):
                px = float(lvl.get("price") or lvl.get("px") or lvl.get("value") or 0)
                qty = float(lvl.get("size") or lvl.get("qty") or lvl.get("quantity") or 0)
            elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
                px, qty = float(lvl[0]), float(lvl[1])
            else:
                continue
            cents = px * 100.0 if 0 < px <= 1.0 else px
            if 0 < cents < 100 and qty > 0:
                out.append((round(cents, 2), qty))
        except (TypeError, ValueError):
            continue
    return sorted(out)


async def _fetch_kalshi_walk(
    client: httpx.AsyncClient, ticker: str, side: str, contracts: int
) -> dict[str, Any]:
    tk = ticker.strip().upper()
    try:
        r = await client.get(f"{KALSHI_BASE}/markets/{tk}/orderbook", params={"depth": 20})
        if r.status_code != 200:
            return {"ok": False, "venue": "kalshi", "ticker": tk, "error": f"HTTP {r.status_code}"}
        yes_asks, no_asks = _parse_kalshi_ob_to_yes_asks(r.json())
        asks = yes_asks if side.lower() == "yes" else no_asks
        walk = _walk_asks(asks, contracts)
        return {"ok": True, "venue": "kalshi", "ticker": tk, "side": side.lower(), **walk}
    except Exception as e:
        return {"ok": False, "venue": "kalshi", "ticker": tk, "error": str(e)[:120]}


async def _fetch_poly_walk(client: httpx.AsyncClient, slug: str, contracts: int) -> dict[str, Any]:
    sl = slug.strip()
    try:
        r = await client.get(f"{POLY_BASE}/markets/{sl}/book")
        if r.status_code != 200:
            return {"ok": False, "venue": "polymarket_us", "slug": sl, "error": f"HTTP {r.status_code}"}
        asks = _parse_poly_book_asks(r.json())
        walk = _walk_asks(asks, contracts)
        return {"ok": True, "venue": "polymarket_us", "slug": sl, **walk}
    except Exception as e:
        return {"ok": False, "venue": "polymarket_us", "slug": sl, "error": str(e)[:120]}


@router.get("/book/compare")
async def book_compare(
    kalshi_ticker: str = Query(..., min_length=2),
    polymarket_slug: str = Query(..., min_length=2),
    contracts: int = Query(100, ge=1, le=50000),
    kalshi_side: str = Query("no", pattern="^(yes|no|YES|NO)$"),
) -> dict[str, Any]:
    """Walk both Kalshi v2 and Polymarket US orderbooks for target contract size."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        k_walk, p_walk = await asyncio.gather(
            _fetch_kalshi_walk(client, kalshi_ticker, kalshi_side, contracts),
            _fetch_poly_walk(client, polymarket_slug, contracts),
        )

    k_slip = k_walk.get("slippage_cents") or 0.0
    p_slip = p_walk.get("slippage_cents") or 0.0
    both_ok = bool(k_walk.get("ok") and p_walk.get("ok"))
    both_full = bool(k_walk.get("fully_filled") and p_walk.get("fully_filled"))

    if not both_ok:
        leg_risk = "UNKNOWN"
    elif not both_full or max(k_slip, p_slip) >= 3.0:
        leg_risk = "HIGH"
    elif max(k_slip, p_slip) >= 1.0:
        leg_risk = "MEDIUM"
    else:
        leg_risk = "LOW"

    # Recommend filling the thinner/higher-slippage leg first to reduce leg risk
    if both_ok:
        bet_first = "polymarket_us" if (p_walk.get("fillable_qty", 0) <= k_walk.get("fillable_qty", 0)) else "kalshi"
    else:
        bet_first = "verify_manually"

    return {
        "contracts": contracts,
        "kalshi": k_walk,
        "polymarket_us": p_walk,
        "leg_risk": leg_risk,
        "bet_first": bet_first,
        "timestamp": int(time.time()),
    }


def _to_cents(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        x = float(val)
        return round(x * 100.0 if x <= 1.0 else x, 1)
    except (TypeError, ValueError):
        return None


@router.get("/ops/grade-card")
async def ops_grade_card(
    positions: str = Query(
        ...,
        description="Comma-separated TICKER:SIDE:ENTRY_C:STAKE_USD entries",
    ),
    drift_alert_cents: float = Query(5.0, ge=1.0, le=40.0),
    spread_alert_cents: float = Query(4.0, ge=1.0, le=40.0),
) -> dict[str, Any]:
    """Grade settled positions from Kalshi result field and compute mark/alerts for active legs."""
    parsed: list[dict[str, Any]] = []
    for raw in positions.split(","):
        parts = [p.strip() for p in raw.strip().split(":")]
        if len(parts) < 4:
            continue
        tk, side, ent_s, stk_s = parts[0].upper(), parts[1].lower(), parts[2], parts[3]
        if side not in ("yes", "no"):
            side = "yes"
        try:
            entry_c = max(1.0, min(99.0, float(ent_s)))
            stake_usd = max(0.01, float(stk_s))
        except ValueError:
            continue
        parsed.append({"ticker": tk, "side": side, "entry_c": entry_c, "stake_usd": stake_usd})

    async def _grade_one(client: httpx.AsyncClient, pos: dict[str, Any]) -> dict[str, Any]:
        tk = pos["ticker"]
        try:
            r = await client.get(f"{KALSHI_BASE}/markets/{tk}")
            if r.status_code != 200:
                return {"ok": False, **pos, "error": f"HTTP {r.status_code}", "alerts": ["FETCH_ERR"]}
            m = r.json().get("market") or r.json()
            status = str(m.get("status") or "unknown").lower()
            result = m.get("result")
            yes_bid = _to_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
            yes_ask = _to_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
            spread_c = round(yes_ask - yes_bid, 1) if (yes_bid is not None and yes_ask is not None) else None

            if pos["side"] == "yes":
                mark_c = yes_bid
            else:
                mark_c = round(100.0 - yes_ask, 1) if yes_ask is not None else None

            entry_p = pos["entry_c"] / 100.0
            contracts = pos["stake_usd"] / entry_p
            drift_c = round(mark_c - pos["entry_c"], 1) if mark_c is not None else None
            alerts: list[str] = []

            settled_pnl = None
            outcome = "OPEN"
            if status in ("finalized", "settled") and result in ("yes", "no"):
                alerts.append("FINALIZED")
                if result == pos["side"]:
                    outcome = "WIN"
                    settled_pnl = round(contracts * (1.0 - entry_p), 2)
                else:
                    outcome = "LOSS"
                    settled_pnl = round(-pos["stake_usd"], 2)
            else:
                if spread_c is not None and spread_c >= spread_alert_cents:
                    alerts.append("WIDE_SPREAD")
                if drift_c is not None and drift_c <= -drift_alert_cents:
                    alerts.append("DRIFT_AGAINST")

            return {
                "ok": True,
                "ticker": tk,
                "title": m.get("yes_sub_title") or m.get("title") or tk,
                "side": pos["side"],
                "entry_c": pos["entry_c"],
                "stake_usd": round(pos["stake_usd"], 2),
                "status": status,
                "result": result,
                "outcome": outcome,
                "settled_pnl_usd": settled_pnl,
                "mark_bid_c": mark_c,
                "spread_c": spread_c,
                "drift_c": drift_c,
                "alerts": alerts,
            }
        except Exception as e:
            return {"ok": False, **pos, "error": str(e)[:120], "alerts": ["FETCH_ERR"]}

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        rows = await asyncio.gather(*[_grade_one(client, p) for p in parsed[:20]])

    settled_pnl_total = round(sum((r.get("settled_pnl_usd") or 0.0) for r in rows), 2)
    wins = sum(1 for r in rows if r.get("outcome") == "WIN")
    losses = sum(1 for r in rows if r.get("outcome") == "LOSS")
    open_cnt = sum(1 for r in rows if r.get("outcome") == "OPEN")
    alert_cnt = sum(len(r.get("alerts") or []) for r in rows)

    return {
        "count": len(rows),
        "wins": wins,
        "losses": losses,
        "open": open_cnt,
        "settled_pnl_usd": settled_pnl_total,
        "alert_count": alert_cnt,
        "positions": list(rows),
        "timestamp": int(time.time()),
    }


async def _maybe_send_webhook(summary_text: str) -> bool:
    url = os.getenv("FLATLINE_ALERT_WEBHOOK", "").strip()
    if not url or not url.startswith("https://"):
        return False
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.post(url, json={"content": summary_text, "text": summary_text})
            return r.status_code < 400
    except Exception:
        return False


@router.post("/ops/preflight")
async def ops_preflight(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """
    Unified pre-trade gate bundling:
      1) Auto-date Polymarket US rebate fee cliff (< 2027-01-01 UTC)
      2) Dual-venue orderbook walk (VWAP, slippage, leg risk)
      3) v8.10 settlement-rule diff
      4) Single-position bankroll cap check (5% default)
      5) Optional env-var webhook ping when notify=true
    """
    kt = str(payload.get("kalshi_ticker") or "").strip().upper()
    ps = str(payload.get("polymarket_slug") or "").strip()
    k_side = str(payload.get("kalshi_side") or "no").lower()
    if k_side not in ("yes", "no"):
        k_side = "no"
    contracts = max(1, int(payload.get("contracts") or 100))
    bankroll_usd = max(50.0, float(payload.get("bankroll_usd") or 1000.0))
    single_cap_pct = max(0.5, min(25.0, float(payload.get("single_cap_pct") or 5.0)))
    rebate_active = rebate_is_active(payload.get("rebate_active"))
    notify = bool(payload.get("notify", False))

    fallback_kp = max(1.0, min(99.0, float(payload.get("kalshi_price_c") or 50.0)))
    fallback_pp = max(1.0, min(99.0, float(payload.get("poly_price_c") or 48.0)))

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        k_walk, p_walk, kd, pd = await asyncio.gather(
            _fetch_kalshi_walk(client, kt, k_side, contracts),
            _fetch_poly_walk(client, ps, contracts),
            _fetch_kalshi(client, kt),
            _fetch_poly(client, ps),
        )

    kp = (k_walk.get("vwap_cents") or fallback_kp) / 100.0
    pp = (p_walk.get("vwap_cents") or fallback_pp) / 100.0
    cost_usd = round(contracts * (kp + pp), 2)
    taker_fees = round(_kalshi_taker_fee(contracts, kp) + _poly_taker_fee(contracts, pp, rebate_active), 2)
    taker_net = round(contracts - cost_usd - taker_fees, 2)
    maker_net = round(contracts - cost_usd, 2)

    single_cap_usd = round(bankroll_usd * (single_cap_pct / 100.0), 2)
    over_cap = cost_usd > single_cap_usd

    if kd.get("ok") and pd.get("ok"):
        rule_verdict, rule_flags = _analyze_diff(
            kd["full_text"], pd["full_text"], kd.get("expiration_time"), pd.get("expiration_time")
        )
    else:
        rule_verdict, rule_flags = "INCOMPLETE", [{"dimension": "fetch", "severity": "WARN", "note": "Could not load both rulebooks"}]

    max_slip = max(k_walk.get("slippage_cents") or 0.0, p_walk.get("slippage_cents") or 0.0)
    if rule_verdict == "MISMATCH_RISK" or over_cap or (k_walk.get("ok") and p_walk.get("ok") and not (k_walk["fully_filled"] and p_walk["fully_filled"])):
        verdict = "SKIP"
    elif taker_net > 0 and rule_verdict == "COMPATIBLE" and max_slip < 2.0:
        verdict = "GO_TAKER"
    elif maker_net > 0 and rule_verdict in ("COMPATIBLE", "REVIEW", "INCOMPLETE"):
        verdict = "MAKER_ONLY"
    else:
        verdict = "SKIP"

    reasons: list[str] = []
    if rule_verdict == "MISMATCH_RISK":
        reasons.append("Settlement-rule conflict detected")
    if over_cap:
        reasons.append(f"Cost ${cost_usd:.2f} exceeds {single_cap_pct}% single cap (${single_cap_usd:.2f})")
    if max_slip >= 2.0:
        reasons.append(f"Slippage {max_slip:.1f}¢ >= 2.0¢ threshold")
    if not rebate_active:
        reasons.append("PM US 70% API rebate expired (full Θ=0.0695 applied)")

    webhook_sent = False
    if notify and verdict != "SKIP":
        webhook_sent = await _maybe_send_webhook(
            f"[FlatLine v9.2] {verdict}: {kt} vs {ps} | {contracts} ctr | TakerNet ${taker_net:.2f} | MakerNet ${maker_net:.2f}"
        )

    return {
        "verdict": verdict,
        "rebate_active": rebate_active,
        "rebate_source": "explicit_override" if payload.get("rebate_active") is not None else "utc_auto_2027_01_01",
        "contracts": contracts,
        "cost_usd": cost_usd,
        "single_cap_usd": single_cap_usd,
        "over_single_cap": over_cap,
        "taker_fees_usd": taker_fees,
        "taker_net_usd": taker_net,
        "maker_net_usd": maker_net,
        "rule_verdict": rule_verdict,
        "rule_flags": rule_flags,
        "kalshi_book": k_walk,
        "polymarket_book": p_walk,
        "reasons": reasons,
        "webhook_sent": webhook_sent,
        "timestamp": int(time.time()),
    }
