"""FlatLine Pro v9.15 — Quant Research Pack.

Implements three research-grounded prediction-market modules on Kalshi v2:
1. GET /scanner/ladder-arb
   Single-venue monotonic strike-ladder coherence scanner across crypto
   threshold binaries (KXBTCD, KXETHD, KXSOLD, KXXRPD, KXDOGED, KXBNBD).
   Detects pairs K1 < K2 where buying YES(K1) + NO(K2) costs <= max_cost_cents,
   guaranteeing >= $1.00 payout ($2.00 when K1 <= spot < K2).
2. GET /flow/kalshi/{ticker}
   Live Order-Flow Imbalance (OFI), top-of-book microprice, Abnormal Trade Size
   (ATS) metrics, >= 2.5x median large-print count, yes_taker_vol_pct, and
   modal fixed-size mechanical_flow_flag (>= 35% share with n >= 15).
3. GET /scanner/calibrated-fade
   Domain x time-to-resolution logistic recalibration scanner
   (logit(p_cal) = b * logit(p_mkt)) using empirical Kalshi slopes from
   arXiv:2602.19520, with volume-weighting guard and exact per-series maker fees.
"""
from __future__ import annotations

import asyncio
import math
import statistics
import time
from collections import Counter
from typing import Any, Callable

import httpx
from fastapi import APIRouter, HTTPException, Query

from hedge_ev_v9_4 import (
    HEADERS,
    HTTP_TIMEOUT,
    KALSHI_BASE,
    _get_series_fee_info,
    _kalshi_maker_fee_scaled,
    _kalshi_taker_fee_scaled,
    _logit,
    _parse_iso_ts,
    _sigmoid,
    _to_cents,
)

router = APIRouter()

LADDER_SERIES_MAP: dict[str, str] = {
    "BTC": "KXBTCD",
    "ETH": "KXETHD",
    "SOL": "KXSOLD",
    "XRP": "KXXRPD",
    "DOGE": "KXDOGED",
    "BNB": "KXBNBD",
}

# Empirical Kalshi domain x horizon logistic slopes b in logit(P(y=1)) = b * logit(p)
# Source: arXiv:2602.19520 (64.7M Kalshi trades, 210,608 markets, cutoff Dec 31, 2025).
# b > 1 => underconfidence / compression toward 50%; b < 1 => overconfidence.
CALIBRATION_SLOPES: dict[str, dict[str, float]] = {
    "sports": {
        "0-1h": 1.10,
        "1-3h": 0.96,
        "3-6h": 0.90,
        "6-12h": 1.01,
        "12-24h": 1.05,
        "24-48h": 1.08,
        "2d-1w": 1.04,
        "1w-1mo": 1.24,
        "1mo+": 1.74,
    },
    "crypto": {
        "0-1h": 0.99,
        "1-3h": 1.01,
        "3-6h": 1.07,
        "6-12h": 1.01,
        "12-24h": 1.01,
        "24-48h": 1.21,
        "2d-1w": 1.12,
        "1w-1mo": 1.09,
        "1mo+": 1.36,
    },
    "finance": {
        "0-1h": 0.96,
        "1-3h": 1.07,
        "3-6h": 1.03,
        "6-12h": 0.97,
        "12-24h": 0.98,
        "24-48h": 0.82,
        "2d-1w": 1.07,
        "1w-1mo": 1.42,
        "1mo+": 1.20,
    },
    "weather": {
        "0-1h": 0.69,
        "1-3h": 0.84,
        "3-6h": 0.74,
        "6-12h": 0.87,
        "12-24h": 0.91,
        "24-48h": 0.97,
        "2d-1w": 1.20,
        "1w-1mo": 1.20,
        "1mo+": 1.37,
    },
    "politics": {
        "0-1h": 1.34,
        "1-3h": 0.93,
        "3-6h": 1.32,
        "6-12h": 1.55,
        "12-24h": 1.48,
        "24-48h": 1.52,
        "2d-1w": 1.83,
        "1w-1mo": 1.83,
        "1mo+": 1.73,
    },
    "entertainment": {
        "0-1h": 0.81,
        "1-3h": 1.02,
        "3-6h": 1.00,
        "6-12h": 0.92,
        "12-24h": 0.89,
        "24-48h": 0.84,
        "2d-1w": 1.07,
        "1w-1mo": 1.11,
        "1mo+": 0.96,
    },
}


def _horizon_bucket(hours_to_close: float) -> str:
    h = max(0.0, float(hours_to_close))
    if h < 1.0:
        return "0-1h"
    if h < 3.0:
        return "1-3h"
    if h < 6.0:
        return "3-6h"
    if h < 12.0:
        return "6-12h"
    if h < 24.0:
        return "12-24h"
    if h < 48.0:
        return "24-48h"
    if h < 168.0:
        return "2d-1w"
    if h < 720.0:
        return "1w-1mo"
    return "1mo+"


def _infer_domain(series_ticker: str) -> str:
    s = (series_ticker or "").upper()
    if any(k in s for k in ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "SUI", "AVAX", "LINK", "ADA", "CRYPTO")):
        return "crypto"
    if any(k in s for k in ("NBA", "NFL", "MLB", "NHL", "WNBA", "NCAA", "UFC", "MLS", "EPL", "ATP", "WTA", "GAME", "SPORT")):
        return "sports"
    if any(k in s for k in ("HIGH", "LOW", "TEMP", "RAIN", "SNOW", "HURR", "WEATH")):
        return "weather"
    if any(k in s for k in ("PRES", "SEN", "HOUSE", "GOV", "ELECT", "POL", "CONG", "TRUMP", "BIDEN")):
        return "politics"
    if any(k in s for k in ("OSC", "EMMY", "GRAM", "BOX", "MOVIE", "NETFLIX", "SONG", "ENT")):
        return "entertainment"
    return "finance"


def _extract_strike(market: dict[str, Any]) -> float | None:
    """Extract numeric strike price from a Kalshi threshold binary market."""
    for key in ("floor_strike", "cap_strike"):
        val = market.get(key)
        if val is not None:
            try:
                f = float(val)
                if math.isfinite(f):
                    return f
            except (TypeError, ValueError):
                pass
    ticker = str(market.get("ticker") or "")
    if "-T" in ticker:
        tail = ticker.rsplit("-T", 1)[-1]
        try:
            f = float(tail)
            if math.isfinite(f):
                return f
        except ValueError:
            pass
    return None


def _extract_yes_no_asks_cents(market: dict[str, Any]) -> tuple[float | None, float | None]:
    """Return (yes_ask_cents, no_ask_cents) from a Kalshi market dict."""
    yes_ask = _to_cents(market.get("yes_ask_dollars") if market.get("yes_ask_dollars") is not None else market.get("yes_ask"))
    no_ask = _to_cents(market.get("no_ask_dollars") if market.get("no_ask_dollars") is not None else market.get("no_ask"))
    if no_ask is None:
        yes_bid = _to_cents(market.get("yes_bid_dollars") if market.get("yes_bid_dollars") is not None else market.get("yes_bid"))
        if yes_bid is not None and 0.0 < yes_bid < 100.0:
            no_ask = round(100.0 - yes_bid, 4)
    if yes_ask is not None and (yes_ask <= 0.0 or yes_ask >= 100.0):
        yes_ask = None
    if no_ask is not None and (no_ask <= 0.0 or no_ask >= 100.0):
        no_ask = None
    return yes_ask, no_ask


def _find_ladder_inversions(
    markets: list[dict[str, Any]],
    max_cost_cents: float = 102.0,
    taker_fee_fn: Callable[[float, float], float] | None = None,
    maker_fee_fn: Callable[[float, float], float] | None = None,
    max_results: int = 50,
) -> list[dict[str, Any]]:
    """Detect monotonic strike-ladder inversions within the same event.

    For two threshold binaries in the same event/expiry with strikes K1 < K2:
    buying YES(K1) + NO(K2) guarantees >= $1.00 (100c) payout at settlement,
    and pays $2.00 (200c) if settlement lands in [K1, K2).
    """
    tf = taker_fee_fn or (lambda ctr, p: _kalshi_taker_fee_scaled(ctr, p, 1.0))
    mf = maker_fee_fn or (lambda ctr, p: _kalshi_maker_fee_scaled(ctr, p, 1.0, False))

    groups: dict[str, list[tuple[float, dict[str, Any], float, float]]] = {}
    for m in markets:
        strike = _extract_strike(m)
        if strike is None:
            continue
        yes_ask, no_ask = _extract_yes_no_asks_cents(m)
        if yes_ask is None and no_ask is None:
            continue
        group_key = str(m.get("event_ticker") or m.get("series_ticker") or "unknown")
        groups.setdefault(group_key, []).append((strike, m, yes_ask or 0.0, no_ask or 0.0))

    inversions: list[dict[str, Any]] = []
    for event_ticker, items in groups.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda x: x[0])
        n = len(items)
        for i in range(n):
            k1, m1, yes_ask_1, _ = items[i]
            if yes_ask_1 <= 0.0 or yes_ask_1 >= 100.0:
                continue
            for j in range(i + 1, n):
                k2, m2, _, no_ask_2 = items[j]
                if k2 <= k1 or no_ask_2 <= 0.0 or no_ask_2 >= 100.0:
                    continue
                total_cost_cents = round(yes_ask_1 + no_ask_2, 4)
                if total_cost_cents > max_cost_cents:
                    continue

                taker_fee_dollars = tf(1.0, yes_ask_1 / 100.0) + tf(1.0, no_ask_2 / 100.0)
                maker_fee_dollars = mf(1.0, yes_ask_1 / 100.0) + mf(1.0, no_ask_2 / 100.0)
                taker_fee_cents = round(taker_fee_dollars * 100.0, 4)
                maker_fee_cents = round(maker_fee_dollars * 100.0, 4)

                gross_edge_cents = round(100.0 - total_cost_cents, 4)
                net_taker_cents = round(gross_edge_cents - taker_fee_cents, 4)
                net_maker_cents = round(gross_edge_cents - maker_fee_cents, 4)

                inversions.append({
                    "event_ticker": event_ticker,
                    "series_ticker": m1.get("series_ticker") or m2.get("series_ticker") or "",
                    "buy_yes_ticker": m1.get("ticker"),
                    "buy_no_ticker": m2.get("ticker"),
                    "strike_low": k1,
                    "strike_high": k2,
                    "strike_gap": round(k2 - k1, 6),
                    "yes_ask_cents": round(yes_ask_1, 2),
                    "no_ask_cents": round(no_ask_2, 2),
                    "total_cost_cents": round(total_cost_cents, 2),
                    "gross_guaranteed_cents": round(gross_edge_cents, 2),
                    "taker_fee_cents": round(taker_fee_cents, 2),
                    "maker_fee_cents": round(maker_fee_cents, 2),
                    "net_taker_cents": round(net_taker_cents, 2),
                    "net_maker_cents": round(net_maker_cents, 2),
                    "middle_jackpot_cents": round(200.0 - total_cost_cents - taker_fee_cents, 2),
                    "strict_taker_arb": net_taker_cents > 0.0,
                    "strict_maker_arb": net_maker_cents > 0.0,
                    "close_time": m1.get("close_time") or m2.get("close_time"),
                })

    inversions.sort(key=lambda r: (r["net_taker_cents"], r["net_maker_cents"], -r["total_cost_cents"]), reverse=True)
    return inversions[:max_results]


def _compute_ats_metrics(
    trades: list[dict[str, Any]],
    fixed_share_threshold: float = 0.35,
    min_trades_for_flag: int = 15,
    large_mult: float = 2.5,
) -> dict[str, Any]:
    """Compute Abnormal Trade Size (ATS) and mechanical fixed-size flow metrics."""
    sizes: list[float] = []
    yes_vol = 0.0
    total_vol = 0.0

    for t in trades:
        raw_sz = t.get("count_fp") if t.get("count_fp") is not None else t.get("count")
        try:
            sz = float(raw_sz)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(sz) or sz <= 0.0:
            continue
        sizes.append(sz)
        total_vol += sz
        side = str(t.get("taker_side") or "").lower()
        if side == "yes":
            yes_vol += sz

    if not sizes:
        return {
            "trade_count": 0,
            "total_volume": 0.0,
            "mean_size": 0.0,
            "median_size": 0.0,
            "std_size": 0.0,
            "max_size": 0.0,
            "ats_ratio": 0.0,
            "ats_z_score": 0.0,
            "large_print_count": 0,
            "large_print_threshold": 0.0,
            "yes_taker_vol_pct": 0.0,
            "modal_size": None,
            "modal_size_count": 0,
            "modal_size_share": 0.0,
            "mechanical_flow_flag": False,
        }

    mean_sz = statistics.fmean(sizes)
    med_sz = statistics.median(sizes)
    std_sz = statistics.pstdev(sizes) if len(sizes) > 1 else 0.0
    max_sz = max(sizes)
    ats_ratio = (max_sz / med_sz) if med_sz > 0.0 else 0.0
    ats_z = ((max_sz - mean_sz) / std_sz) if std_sz > 0.0 else 0.0

    large_threshold = large_mult * med_sz
    large_print_count = sum(1 for sz in sizes if sz >= large_threshold and med_sz > 0.0)

    rounded_counts = Counter(round(sz, 4) for sz in sizes)
    modal_size, modal_count = rounded_counts.most_common(1)[0]
    modal_share = modal_count / len(sizes)
    mechanical_flag = (len(sizes) >= min_trades_for_flag) and (modal_share >= fixed_share_threshold)

    return {
        "trade_count": len(sizes),
        "total_volume": round(total_vol, 2),
        "mean_size": round(mean_sz, 2),
        "median_size": round(med_sz, 2),
        "std_size": round(std_sz, 2),
        "max_size": round(max_sz, 2),
        "ats_ratio": round(ats_ratio, 2),
        "ats_z_score": round(ats_z, 2),
        "large_print_count": large_print_count,
        "large_print_threshold": round(large_threshold, 2),
        "yes_taker_vol_pct": round((yes_vol / total_vol) * 100.0, 2) if total_vol > 0.0 else 0.0,
        "modal_size": modal_size,
        "modal_size_count": modal_count,
        "modal_size_share": round(modal_share, 4),
        "mechanical_flow_flag": mechanical_flag,
    }


def _logistic_recalibrate(
    prob: float,
    domain: str,
    hours_to_close: float,
) -> dict[str, Any]:
    """Recalibrate a market probability using arXiv:2602.19520 domain x horizon slopes."""
    p = max(0.005, min(0.995, float(prob)))
    dom = (domain or "finance").strip().lower()
    if dom not in CALIBRATION_SLOPES:
        dom = "finance"
    bucket = _horizon_bucket(hours_to_close)
    slope_b = CALIBRATION_SLOPES[dom][bucket]
    p_cal = _sigmoid(slope_b * _logit(p))
    edge_pp = (p_cal - p) * 100.0
    if slope_b > 1.03:
        bias_label = "underconfidence"
    elif slope_b < 0.97:
        bias_label = "overconfidence"
    else:
        bias_label = "near_calibrated"
    return {
        "domain": dom,
        "bucket": bucket,
        "slope_b": round(slope_b, 2),
        "market_prob": round(p, 4),
        "calibrated_prob": round(p_cal, 4),
        "edge_pp": round(edge_pp, 2),
        "bias_label": bias_label,
    }


def _parse_ob_levels(raw_levels: Any) -> list[tuple[float, float]]:
    """Parse Kalshi orderbook levels into sorted descending [(price_cents, qty), ...]."""
    if not isinstance(raw_levels, list):
        return []
    parsed: list[tuple[float, float]] = []
    for lvl in raw_levels:
        if not isinstance(lvl, (list, tuple)) or len(lvl) < 2:
            continue
        p = _to_cents(lvl[0])
        try:
            q = float(lvl[1])
        except (TypeError, ValueError):
            continue
        if p is not None and math.isfinite(q) and q > 0.0 and 0.0 < p < 100.0:
            parsed.append((p, q))
    parsed.sort(key=lambda x: x[0], reverse=True)
    return parsed


@router.get("/scanner/ladder-arb")
async def scanner_ladder_arb(
    symbols: str = Query("BTC,ETH,SOL", description="Comma-separated symbols (BTC,ETH,SOL,XRP,DOGE,BNB)"),
    max_cost_cents: float = Query(102.0, ge=50.0, le=120.0, description="Max YES(K1)+NO(K2) cost in cents"),
    limit_per_series: int = Query(80, ge=10, le=200),
) -> dict[str, Any]:
    """Single-venue monotonic strike-ladder coherence scanner across Kalshi v2 crypto binaries."""
    req_syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    series_list = [LADDER_SERIES_MAP[s] for s in req_syms if s in LADDER_SERIES_MAP]
    if not series_list:
        raise HTTPException(status_code=400, detail=f"No valid symbols in '{symbols}'. Supported: {', '.join(LADDER_SERIES_MAP)}")

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        async def _fetch_series(series: str) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
            fee_info = await _get_series_fee_info(client, series)
            try:
                r = await client.get(
                    f"{KALSHI_BASE}/markets",
                    params={"series_ticker": series, "status": "open", "limit": limit_per_series},
                )
                r.raise_for_status()
                mkts = r.json().get("markets", [])
            except Exception:
                mkts = []
            return series, mkts, fee_info

        results = await asyncio.gather(*(_fetch_series(s) for s in series_list))

    all_inversions: list[dict[str, Any]] = []
    scanned_summary: list[dict[str, Any]] = []
    for series, mkts, fee_info in results:
        fm = float(fee_info.get("fee_multiplier") or 1.0)
        has_mf = bool(fee_info.get("has_maker_fee"))
        invs = _find_ladder_inversions(
            mkts,
            max_cost_cents=max_cost_cents,
            taker_fee_fn=lambda ctr, p, _fm=fm: _kalshi_taker_fee_scaled(ctr, p, _fm),
            maker_fee_fn=lambda ctr, p, _fm=fm, _hm=has_mf: _kalshi_maker_fee_scaled(ctr, p, _fm, _hm),
        )
        all_inversions.extend(invs)
        scanned_summary.append({
            "series": series,
            "markets_scanned": len(mkts),
            "inversions_found": len(invs),
            "fee_multiplier": fm,
            "has_maker_fee": has_mf,
        })

    all_inversions.sort(key=lambda r: (r["net_taker_cents"], r["net_maker_cents"], -r["total_cost_cents"]), reverse=True)
    strict_taker = sum(1 for r in all_inversions if r["strict_taker_arb"])
    strict_maker = sum(1 for r in all_inversions if r["strict_maker_arb"])

    return {
        "as_of_ts": int(time.time()),
        "venue": "kalshi_v2",
        "max_cost_cents": max_cost_cents,
        "series_summary": scanned_summary,
        "count": len(all_inversions),
        "strict_taker_arb_count": strict_taker,
        "strict_maker_arb_count": strict_maker,
        "opportunities": all_inversions[:50],
    }


@router.get("/flow/kalshi/{ticker}")
async def flow_kalshi_ticker(
    ticker: str,
    depth: int = Query(10, ge=1, le=50),
    trades_limit: int = Query(60, ge=10, le=200),
) -> dict[str, Any]:
    """Live OFI, top-of-book microprice, ATS metrics, and mechanical fixed-size flow monitor."""
    tk = ticker.strip().upper()
    if not tk:
        raise HTTPException(status_code=400, detail="Ticker is required.")

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        mkt_task = client.get(f"{KALSHI_BASE}/markets/{tk}")
        ob_task = client.get(f"{KALSHI_BASE}/markets/{tk}/orderbook", params={"depth": depth})
        tr_task = client.get(f"{KALSHI_BASE}/markets/trades", params={"ticker": tk, "limit": trades_limit})
        mkt_r, ob_r, tr_r = await asyncio.gather(mkt_task, ob_task, tr_task, return_exceptions=True)

    if isinstance(mkt_r, Exception) or mkt_r.status_code >= 400:
        raise HTTPException(status_code=404, detail=f"Kalshi market not found: {tk}")

    mkt = mkt_r.json().get("market", {})
    ob_payload = ob_r.json() if (not isinstance(ob_r, Exception) and ob_r.status_code == 200) else {}
    tr_payload = tr_r.json() if (not isinstance(tr_r, Exception) and tr_r.status_code == 200) else {}

    ob_root = ob_payload.get("orderbook_fp") or ob_payload.get("orderbook") or {}
    yes_levels = _parse_ob_levels(ob_root.get("yes_dollars") or ob_root.get("yes"))
    no_levels = _parse_ob_levels(ob_root.get("no_dollars") or ob_root.get("no"))

    yes_bid_top = yes_levels[0][0] if yes_levels else None
    yes_bid_qty = yes_levels[0][1] if yes_levels else 0.0
    no_bid_top = no_levels[0][0] if no_levels else None
    no_bid_qty = no_levels[0][1] if no_levels else 0.0

    yes_ask_top = round(100.0 - no_bid_top, 2) if no_bid_top is not None else None
    spread_cents = round(yes_ask_top - yes_bid_top, 2) if (yes_ask_top is not None and yes_bid_top is not None) else None
    mid_cents = round((yes_ask_top + yes_bid_top) / 2.0, 2) if (yes_ask_top is not None and yes_bid_top is not None) else None

    microprice_cents: float | None = None
    if yes_bid_top is not None and yes_ask_top is not None and (yes_bid_qty + no_bid_qty) > 0.0:
        microprice_cents = round(
            (yes_bid_top * no_bid_qty + yes_ask_top * yes_bid_qty) / (yes_bid_qty + no_bid_qty),
            2,
        )

    yes_depth_total = sum(q for _, q in yes_levels)
    no_depth_total = sum(q for _, q in no_levels)
    total_depth = yes_depth_total + no_depth_total
    ofi = round((yes_depth_total - no_depth_total) / total_depth, 4) if total_depth > 0.0 else 0.0

    trades = tr_payload.get("trades", [])
    ats = _compute_ats_metrics(trades)

    return {
        "as_of_ts": int(time.time()),
        "ticker": tk,
        "title": mkt.get("title") or "",
        "status": mkt.get("status") or "",
        "volume": mkt.get("volume_fp") or mkt.get("volume") or 0,
        "open_interest": mkt.get("open_interest_fp") or mkt.get("open_interest") or 0,
        "book": {
            "depth_requested": depth,
            "yes_bid_cents": yes_bid_top,
            "yes_ask_cents": yes_ask_top,
            "yes_bid_qty": round(yes_bid_qty, 2),
            "yes_ask_qty": round(no_bid_qty, 2),
            "mid_cents": mid_cents,
            "microprice_cents": microprice_cents,
            "spread_cents": spread_cents,
            "yes_depth_total": round(yes_depth_total, 2),
            "no_depth_total": round(no_depth_total, 2),
            "ofi": ofi,
            "ofi_lean": "YES" if ofi >= 0.15 else ("NO" if ofi <= -0.15 else "BALANCED"),
        },
        "flow": ats,
    }


@router.get("/scanner/calibrated-fade")
async def scanner_calibrated_fade(
    series: str = Query("KXBTCD,KXETHD", description="Comma-separated Kalshi series tickers"),
    min_volume: float = Query(250.0, ge=0.0, description="Volume-weighting guard (arXiv:2612.15568)"),
    min_edge_pp: float = Query(1.5, ge=0.0, le=30.0, description="Minimum abs calibrated edge in percentage points"),
    limit: int = Query(60, ge=10, le=200),
) -> dict[str, Any]:
    """Domain x time-to-resolution logistic recalibration scanner (arXiv:2602.19520)."""
    series_list = [s.strip().upper() for s in series.split(",") if s.strip()]
    if not series_list:
        raise HTTPException(status_code=400, detail="At least one series ticker is required.")

    now_ts = int(time.time())

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        async def _fetch_one(ser: str) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
            fee_info = await _get_series_fee_info(client, ser)
            try:
                r = await client.get(
                    f"{KALSHI_BASE}/markets",
                    params={"series_ticker": ser, "status": "open", "limit": limit},
                )
                r.raise_for_status()
                mkts = r.json().get("markets", [])
            except Exception:
                mkts = []
            return ser, mkts, fee_info

        results = await asyncio.gather(*(_fetch_one(s) for s in series_list))

    candidates: list[dict[str, Any]] = []
    skipped_low_vol = 0

    for ser, mkts, fee_info in results:
        domain = _infer_domain(ser)
        fm = float(fee_info.get("fee_multiplier") or 1.0)
        has_mf = bool(fee_info.get("has_maker_fee"))

        for m in mkts:
            raw_vol = m.get("volume_fp") if m.get("volume_fp") is not None else m.get("volume")
            try:
                vol = float(raw_vol or 0.0)
            except (TypeError, ValueError):
                vol = 0.0
            if vol < min_volume:
                skipped_low_vol += 1
                continue

            yes_ask, no_ask = _extract_yes_no_asks_cents(m)
            yes_bid = _to_cents(m.get("yes_bid_dollars") if m.get("yes_bid_dollars") is not None else m.get("yes_bid"))
            if yes_ask is not None and yes_bid is not None and 0.0 < yes_bid < yes_ask < 100.0:
                mid_cents = (yes_ask + yes_bid) / 2.0
            elif yes_ask is not None and 0.0 < yes_ask < 100.0:
                mid_cents = yes_ask
            else:
                continue

            close_ts = _parse_iso_ts(m.get("close_time") or m.get("expiration_time"))
            if close_ts is None or close_ts <= now_ts:
                continue
            hours_to_close = (close_ts - now_ts) / 3600.0

            cal = _logistic_recalibrate(mid_cents / 100.0, domain, hours_to_close)
            abs_edge_pp = abs(cal["edge_pp"])
            if abs_edge_pp < min_edge_pp:
                continue

            rec_side = "YES" if cal["edge_pp"] > 0 else "NO"
            entry_price_prob = (mid_cents / 100.0) if rec_side == "YES" else (1.0 - mid_cents / 100.0)
            maker_fee_cents = round(_kalshi_maker_fee_scaled(1.0, entry_price_prob, fm, has_mf) * 100.0, 2)
            net_maker_edge_pp = round(abs_edge_pp - maker_fee_cents, 2)

            candidates.append({
                "series": ser,
                "ticker": m.get("ticker"),
                "title": m.get("title") or "",
                "domain": cal["domain"],
                "horizon_bucket": cal["bucket"],
                "hours_to_close": round(hours_to_close, 1),
                "slope_b": cal["slope_b"],
                "bias_label": cal["bias_label"],
                "volume": round(vol, 1),
                "mid_cents": round(mid_cents, 2),
                "calibrated_cents": round(cal["calibrated_prob"] * 100.0, 2),
                "raw_edge_pp": cal["edge_pp"],
                "recommended_side": rec_side,
                "maker_fee_cents": maker_fee_cents,
                "net_maker_edge_pp": net_maker_edge_pp,
                "yes_ask_cents": yes_ask,
                "no_ask_cents": no_ask,
            })

    candidates.sort(key=lambda r: (r["net_maker_edge_pp"], r["volume"]), reverse=True)
    return {
        "as_of_ts": now_ts,
        "source": "arXiv:2602.19520",
        "series": series_list,
        "min_volume": min_volume,
        "min_edge_pp": min_edge_pp,
        "skipped_low_volume": skipped_low_vol,
        "count": len(candidates),
        "opportunities": candidates[:50],
    }
