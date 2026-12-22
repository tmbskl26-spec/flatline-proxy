"""
FlatLine Pro v9.9 — Research-Backed Prediction Market Edges:
  - GET /scanner/longshot-fade   (GWU Jan 2026 favorite-longshot bias maker scanner)
  - GET /router/best-venue       (Cross-venue fee-adjusted smart order router: Kalshi v2 vs PM US)
  - GET /markets/fee-check       (Per-series actual Kalshi v2 fee_type/fee_multiplier inspector)
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any

import httpx
from fastapi import APIRouter, Query

from hedge_ev_v9_4 import (
    HEADERS,
    HTTP_TIMEOUT,
    KALSHI_BASE,
    _kalshi_taker_fee,
    _pm_us_taker_fee,
    _to_cents,
)

router = APIRouter(tags=["flatline-v9-9-edges"])

_SCAN_SERIES = [
    "KXNBAGAME",
    "KXNHLGAME",
    "KXNFLGAME",
    "KXEPLGAME",
    "KXLALIGAGAME",
    "KXBTCD",
    "KXETHD",
    "KXSOLD",
    "KXXRPD",
    "KXDOGED",
    "KXBNBD",
]

_SERIES_FEE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


async def _get_series_fee_info(client: httpx.AsyncClient, series_ticker: str) -> dict[str, Any]:
    ser = series_ticker.strip().upper()
    now = time.time()
    cached = _SERIES_FEE_CACHE.get(ser)
    if cached and (now - cached[0]) < 3600:
        return cached[1]
    try:
        r = await client.get(f"{KALSHI_BASE}/series/{ser}")
        if r.status_code == 200:
            s = (r.json() or {}).get("series") or {}
            info = {
                "series": ser,
                "fee_type": s.get("fee_type") or "quadratic",
                "fee_multiplier": float(s.get("fee_multiplier") or 1.0),
                "has_maker_fee": "maker" in str(s.get("fee_type") or "").lower(),
            }
            _SERIES_FEE_CACHE[ser] = (now, info)
            return info
    except Exception:
        pass
    return {"series": ser, "fee_type": "unknown_assume_quadratic", "fee_multiplier": 1.0, "has_maker_fee": False}


def _parse_ask_ladder_from_opp_bids(opp_levels: list[Any] | None) -> list[tuple[float, float]]:
    """
    On Kalshi binary books, buying YES at price P matches resting NO bids at (1 - P).
    Returns sorted ascending list of (ask_dollars, qty) tuples.
    """
    if not opp_levels:
        return []
    out: list[tuple[float, float]] = []
    for row in opp_levels:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            try:
                bp = float(row[0])
                qty = float(row[1])
                if bp > 1.0:
                    bp /= 100.0
                if 0.0 < bp < 1.0 and qty > 0:
                    ask_p = round(1.0 - bp, 4)
                    if 0.0 < ask_p < 1.0:
                        out.append((ask_p, qty))
            except (TypeError, ValueError):
                continue
    out.sort(key=lambda x: x[0])
    return out


def _sweep_cost(ladder: list[tuple[float, float]], target_qty: float, fee_fn) -> dict[str, Any]:
    rem = target_qty
    gross = 0.0
    fees = 0.0
    filled = 0.0
    for px, avail in ladder:
        if rem <= 1e-9:
            break
        take = min(rem, avail)
        gross += take * px
        fees += fee_fn(take, px)
        filled += take
        rem -= take
    total = gross + fees
    avg_eff = (total / filled) if filled > 0 else None
    return {
        "filled_contracts": round(filled, 2),
        "gross_usd": round(gross, 2),
        "fees_usd": round(fees, 2),
        "total_usd": round(total, 2),
        "avg_eff_cents": round(avg_eff * 100.0, 2) if avg_eff is not None else None,
        "unfilled_contracts": round(max(0.0, rem), 2),
    }


# ---------------------------------------------------------------------------
# 1. Per-Series Actual Kalshi Fee Inspector
# ---------------------------------------------------------------------------

@router.get("/markets/fee-check")
async def market_fee_check(
    ticker: str = Query(..., description="Kalshi market or series ticker (e.g. KXNBAGAME-26DEC25DENGSW-GSW or KXNBAGAME)"),
    price_cents: float = Query(50.0, ge=1.0, le=99.0),
    contracts: float = Query(100.0, ge=1.0, le=10000.0),
) -> dict[str, Any]:
    """Inspect Kalshi v2 series-level fee_type and fee_multiplier so maker/taker EV isn't overstated."""
    tk = ticker.strip().upper()
    ser = tk.split("-", 1)[0]
    p = price_cents / 100.0
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        info = await _get_series_fee_info(client, ser)
    mult = float(info.get("fee_multiplier") or 1.0)
    base_taker = _kalshi_taker_fee(contracts, p)
    scaled_taker = math.ceil(0.07 * mult * contracts * p * (1.0 - p) * 100.0 - 1e-12) / 100.0
    est_maker = round(0.0175 * mult * contracts * p * (1.0 - p), 2) if info.get("has_maker_fee") else 0.0
    return {
        "ok": True,
        "ticker": tk,
        "series": ser,
        "fee_type": info["fee_type"],
        "fee_multiplier": mult,
        "has_maker_fee_flag": info["has_maker_fee"],
        "contracts": contracts,
        "price_cents": price_cents,
        "estimated_taker_fee_usd": scaled_taker,
        "base_taker_fee_usd": base_taker,
        "estimated_maker_fee_usd": est_maker,
        "note": "Reads live Kalshi v2 /series/{series} fee metadata. Always verify actual fee line on fills.",
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 2. Favorite-Longshot Bias Maker Scanner (GWU Jan 2026 study)
# ---------------------------------------------------------------------------

@router.get("/scanner/longshot-fade")
async def scan_longshot_fade(
    series: str = Query("ALL", description="ALL or comma-separated Kalshi series tickers"),
    min_fav_cents: float = Query(82.0, ge=70.0, le=97.0, description="Minimum implied probability of the favorite side (NO of longshot or YES favorite)"),
    max_fav_cents: float = Query(96.0, ge=75.0, le=98.0, description="Maximum price to avoid 99c dead-capital traps"),
    min_volume: float = Query(500.0, ge=0.0, le=1000000.0),
) -> dict[str, Any]:
    """
    Scan live Kalshi v2 markets for favorite-longshot bias candidates:
    - Fading overpriced retail YES longshots (4c-18c) by resting a maker bid on NO (82c-96c)
    - High-probability YES favorites (82c-96c) with tight spreads and real volume
    """
    s_raw = series.strip().upper()
    target_series = _SCAN_SERIES if s_raw == "ALL" else [x.strip() for x in s_raw.split(",") if x.strip()]

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        async def _scan_ser(ser: str) -> list[dict[str, Any]]:
            fee_info, r_ev = await asyncio.gather(
                _get_series_fee_info(client, ser),
                client.get(
                    f"{KALSHI_BASE}/events",
                    params={"series_ticker": ser, "status": "open", "with_nested_markets": "true", "limit": 20},
                ),
            )
            if r_ev.status_code != 200:
                return []
            found: list[dict[str, Any]] = []
            for ev in (r_ev.json() or {}).get("events") or []:
                for m in (ev.get("markets") or []):
                    if str(m.get("status") or "").lower() not in ("open", "active"):
                        continue
                    vol = float(m.get("volume_fp") or m.get("volume") or 0)
                    if vol < min_volume:
                        continue
                    yb = _to_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
                    ya = _to_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
                    nb = _to_cents(m.get("no_bid_dollars") or m.get("no_bid"))
                    na = _to_cents(m.get("no_ask_dollars") or m.get("no_ask"))
                    if yb is None or ya is None:
                        continue
                    sp = round(ya - yb, 1)
                    if sp > 6.0:
                        continue
                    tk = str(m.get("ticker") or "")
                    lbl = str(m.get("yes_sub_title") or m.get("title") or "")[:60]

                    # Case A: Fade YES longshot by buying NO at maker bid
                    if nb is not None and min_fav_cents <= nb <= max_fav_cents:
                        yield_pct = round(((100.0 - nb) / nb) * 100.0, 2)
                        found.append({
                            "series": ser,
                            "ticker": tk,
                            "label": lbl,
                            "play": "FADE_LONGSHOT_BUY_NO",
                            "maker_entry_cents": nb,
                            "ask_cents": na,
                            "spread_cents": sp,
                            "max_return_on_risk_pct": yield_pct,
                            "volume": round(vol, 0),
                            "fee_type": fee_info["fee_type"],
                            "has_maker_fee": fee_info["has_maker_fee"],
                        })
                    # Case B: High-probability YES favorite
                    elif min_fav_cents <= yb <= max_fav_cents:
                        yield_pct = round(((100.0 - yb) / yb) * 100.0, 2)
                        found.append({
                            "series": ser,
                            "ticker": tk,
                            "label": lbl,
                            "play": "BUY_FAVORITE_YES",
                            "maker_entry_cents": yb,
                            "ask_cents": ya,
                            "spread_cents": sp,
                            "max_return_on_risk_pct": yield_pct,
                            "volume": round(vol, 0),
                            "fee_type": fee_info["fee_type"],
                            "has_maker_fee": fee_info["has_maker_fee"],
                        })
            return found

        batches = await asyncio.gather(*[_scan_ser(s) for s in target_series])

    items: list[dict[str, Any]] = []
    for b in batches:
        items.extend(b)
    # Prefer high volume & tight spreads, then clean yield
    items.sort(key=lambda x: (x["has_maker_fee"], -min(x["volume"], 50000), x["spread_cents"]))
    return {
        "ok": True,
        "series_scanned": target_series,
        "candidates_found": len(items),
        "candidates": items[:35],
        "note": "Inspired by GWU Jan 2026 Kalshi favorite-longshot bias study. Always prefer maker limits and verify no late injury/news catalyst.",
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 3. Cross-Venue Fee-Adjusted Smart Order Router (Kalshi v2 vs PM US)
# ---------------------------------------------------------------------------

@router.get("/router/best-venue")
async def route_best_venue(
    kalshi_ticker: str = Query(..., description="Kalshi market ticker"),
    size_contracts: float = Query(100.0, ge=1.0, le=5000.0),
    side: str = Query("yes", pattern="^(yes|no)$"),
    pm_us_ask_cents: float | None = Query(None, ge=1.0, le=99.0, description="Optional Polymarket US ask in cents for comparison"),
    pm_us_depth_contracts: float = Query(500.0, ge=1.0, le=50000.0),
) -> dict[str, Any]:
    """Sweep live Kalshi v2 orderbook_fp ladder and compare fee-adjusted fill cost vs Polymarket US."""
    tk = kalshi_ticker.strip().upper()
    ser = tk.split("-", 1)[0]
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        fee_info, r_ob = await asyncio.gather(
            _get_series_fee_info(client, ser),
            client.get(f"{KALSHI_BASE}/markets/{tk}/orderbook"),
        )
    if r_ob.status_code != 200:
        return {"ok": False, "error": f"Kalshi orderbook HTTP {r_ob.status_code}", "ticker": tk}
    ob_raw = r_ob.json() or {}
    ob = ob_raw.get("orderbook_fp") or ob_raw.get("orderbook") or {}
    opp_levels = ob.get("no_dollars") if side == "yes" else ob.get("yes_dollars")
    k_ladder = _parse_ask_ladder_from_opp_bids(opp_levels)

    mult = float(fee_info.get("fee_multiplier") or 1.0)
    def _k_fee(q: float, p: float) -> float:
        return math.ceil(0.07 * mult * q * p * (1.0 - p) * 100.0 - 1e-12) / 100.0

    k_only = _sweep_cost(k_ladder, size_contracts, _k_fee)

    # Compare vs Polymarket US if quote provided
    pm_only = None
    best_split = None
    recommended = "kalshi"
    if pm_us_ask_cents is not None:
        pm_ladder = [(pm_us_ask_cents / 100.0, pm_us_depth_contracts)]
        pm_only = _sweep_cost(pm_ladder, size_contracts, _pm_us_taker_fee)

        # Merge fee-adjusted ladders across both venues
        merged: list[tuple[float, str, float, float]] = []
        for px, qty in k_ladder:
            eff = px + _k_fee(1.0, px)
            merged.append((eff, "kalshi", px, qty))
        for px, qty in pm_ladder:
            eff = px + _pm_us_taker_fee(1.0, px)
            merged.append((eff, "polymarket_us", px, qty))
        merged.sort(key=lambda x: x[0])

        rem = size_contracts
        k_qty = 0.0
        pm_qty = 0.0
        tot_cost = 0.0
        for eff, ven, raw_px, avail in merged:
            if rem <= 1e-9:
                break
            take = min(rem, avail)
            if ven == "kalshi":
                k_qty += take
                tot_cost += take * raw_px + _k_fee(take, raw_px)
            else:
                pm_qty += take
                tot_cost += take * raw_px + _pm_us_taker_fee(take, raw_px)
            rem -= take

        best_split = {
            "kalshi_contracts": round(k_qty, 2),
            "polymarket_us_contracts": round(pm_qty, 2),
            "total_cost_usd": round(tot_cost, 2),
            "avg_eff_cents": round((tot_cost / size_contracts) * 100.0, 2) if rem <= 1e-6 else None,
            "savings_vs_kalshi_only_usd": round(k_only["total_usd"] - tot_cost, 2) if k_only["unfilled_contracts"] == 0 else None,
            "savings_vs_pm_only_usd": round(pm_only["total_usd"] - tot_cost, 2) if pm_only["unfilled_contracts"] == 0 else None,
        }
        if k_qty > 0 and pm_qty > 0:
            recommended = "split"
        elif pm_qty > 0:
            recommended = "polymarket_us"

    return {
        "ok": True,
        "ticker": tk,
        "side": side,
        "size_contracts": size_contracts,
        "kalshi_fee_info": fee_info,
        "kalshi_only": k_only,
        "polymarket_us_only": pm_only,
        "smart_split": best_split,
        "recommended_route": recommended,
        "note": "Fee-adjusted level-by-level routing across Kalshi v2 orderbook_fp and Polymarket US (70% rebate through 2027-01-01).",
        "timestamp": int(time.time()),
    }
