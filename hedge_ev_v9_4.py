"""
FlatLine Pro v9.4 — Sharp Consensus +EV Scanner, Live Hedge Calculator &
In-Game Multi-Dip Hedging Strategy Simulator/Backtester

Endpoints:
  - GET /hedge/live-calc             (fee-adjusted Equal-Profit Lock, Free-Roll & Loss-Cap hedge math)
  - GET /simulate/hedge-strategies   (Monte Carlo full-game dip/rebound simulator comparing 5 hedge strategies)
  - GET /backtest/hedge-strategies   (replays settled Kalshi v2 1-min candlesticks across all 5 hedge strategies)
  - GET /scanner/ev                  (Sharp consensus devig +EV scanner vs Kalshi v2 / Polymarket US orderbooks)
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Query

from fee_engine import (
    PM_US_REBATE_EXPIRY_UTC as PM_REBATE_END,
    compute_venue_fee_usd,
    fee_meta_summary,
    infer_series_maker_fee,
    kalshi_maker_fee_usd,
    kalshi_taker_fee_usd,
    pm_us_taker_fee_usd,
)

router = APIRouter(tags=["flatline-v9-4-hedge-ev"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ODDS_API_BASE = "https://api.the-odds-api.com/v4"
HTTP_TIMEOUT = httpx.Timeout(12.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.14"}


def _kalshi_taker_fee(contracts: float, price: float) -> float:
    return kalshi_taker_fee_usd(contracts, price, fee_multiplier=1.0)


def _kalshi_taker_fee_scaled(contracts: float, price: float, fee_multiplier: float = 1.0) -> float:
    return kalshi_taker_fee_usd(contracts, price, fee_multiplier=fee_multiplier)


def _kalshi_maker_fee_scaled(
    contracts: float,
    price: float,
    fee_multiplier: float = 1.0,
    has_maker_fee: bool = False,
) -> float:
    return kalshi_maker_fee_usd(
        contracts,
        price,
        fee_multiplier=fee_multiplier,
        has_maker_fee=has_maker_fee,
    )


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


def _pm_us_taker_fee(contracts: float, price: float) -> float:
    return pm_us_taker_fee_usd(contracts, price)


def _fee(
    venue: str,
    contracts: float,
    price: float,
    fee_mode: str,
    *,
    fee_multiplier: float = 1.0,
    has_maker_fee: bool | None = None,
    series: str | None = None,
) -> float:
    return compute_venue_fee_usd(
        venue,
        contracts,
        price,
        fee_mode,
        fee_multiplier=fee_multiplier,
        has_maker_fee=has_maker_fee,
        series=series,
    )


def _to_cents(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        x = float(val)
        return round(x * 100.0 if x <= 1.0 else x, 2)
    except (TypeError, ValueError):
        return None


def _parse_iso_ts(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _logit(p: float) -> float:
    p = max(0.005, min(0.995, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 12.0:
        return 0.9999
    if x <= -12.0:
        return 0.0001
    return 1.0 / (1.0 + math.exp(-x))


# ---------------------------------------------------------------------------
# 1. Live Hedge Calculator (Equal-Profit Lock / Free-Roll / Loss-Cap)
# ---------------------------------------------------------------------------

@router.get("/hedge/live-calc")
async def hedge_live_calc(
    entry_cents: float = Query(52.0, ge=1.0, le=99.0, description="Original position entry price in cents"),
    stake_usd: float = Query(25.0, ge=1.0, le=1000.0, description="Original stake in USD"),
    current_yes_cents: float = Query(68.0, ge=1.0, le=99.0, description="Current price of your original side in cents"),
    venue: str = Query("kalshi", pattern="^(kalshi|polymarket_us)$"),
    fee_mode: str = Query("maker", pattern="^(maker|taker)$"),
    series: str = Query("KXNBAGAME", description="Kalshi series ticker for accurate maker/taker fee scaling"),
    fee_multiplier: float = Query(1.0, ge=0.0, le=5.0),
) -> dict[str, Any]:
    """Compute exact fee-adjusted hedging options for an open binary position."""
    entry_p = entry_cents / 100.0
    cur_p = current_yes_cents / 100.0
    opp_p = max(0.01, min(0.99, 1.0 - cur_p))  # Price to buy opposite side
    contracts = stake_usd / entry_p
    has_mf = infer_series_maker_fee(series) if venue == "kalshi" else False
    fee_in = _fee(venue, contracts, entry_p, fee_mode, fee_multiplier=fee_multiplier, has_maker_fee=has_mf, series=series)
    total_in = stake_usd + fee_in

    # A) Hold to settlement (no hedge)
    hold_win = round(contracts - total_in, 2)
    hold_loss = round(-total_in, 2)

    # B) Equal-Profit Lock (buy same number of opposite contracts)
    h_ctr_eq = contracts
    h_cost_eq = h_ctr_eq * opp_p
    h_fee_eq = _fee(venue, h_ctr_eq, opp_p, fee_mode, fee_multiplier=fee_multiplier, has_maker_fee=has_mf, series=series)
    locked_pnl_eq = round(contracts - total_in - h_cost_eq - h_fee_eq, 2)

    # C) Free-Roll Hedge (buy enough opposite contracts so if original loses, net P/L = $0)
    # Solve: h * (1 - opp_p - fee_rate) = total_in
    per_ctr_profit_opp = max(0.01, 1.0 - opp_p - _fee(venue, 1.0, opp_p, fee_mode, fee_multiplier=fee_multiplier, has_maker_fee=has_mf, series=series))
    h_ctr_fr = min(contracts, total_in / per_ctr_profit_opp)
    h_cost_fr = h_ctr_fr * opp_p
    h_fee_fr = _fee(venue, h_ctr_fr, opp_p, fee_mode, fee_multiplier=fee_multiplier, has_maker_fee=has_mf, series=series)
    fr_if_orig_wins = round(contracts - total_in - h_cost_fr - h_fee_fr, 2)
    fr_if_orig_loses = round(h_ctr_fr - total_in - h_cost_fr - h_fee_fr, 2)

    # D) Partial 50% Lock (hedge half the position)
    h_ctr_half = contracts * 0.5
    h_cost_half = h_ctr_half * opp_p
    h_fee_half = _fee(venue, h_ctr_half, opp_p, fee_mode, fee_multiplier=fee_multiplier, has_maker_fee=has_mf, series=series)
    half_if_orig_wins = round(contracts - total_in - h_cost_half - h_fee_half, 2)
    half_if_orig_loses = round(h_ctr_half - total_in - h_cost_half - h_fee_half, 2)

    # Breakeven opposite price to guarantee $0+ equal-profit lock
    be_opp_c = round(max(1.0, min(99.0, (1.0 - entry_p) * 100.0)), 2)

    return {
        "ok": True,
        "venue": venue,
        "fee_mode": fee_mode,
        "fee_meta": fee_meta_summary(series if venue == "kalshi" else None),
        "position": {
            "entry_cents": entry_cents,
            "current_cents": current_yes_cents,
            "opposite_cents": round(opp_p * 100.0, 2),
            "contracts": round(contracts, 2),
            "stake_usd": stake_usd,
            "entry_fee_usd": round(fee_in, 2),
            "breakeven_opposite_cents": be_opp_c,
        },
        "strategies": [
            {
                "name": "Hold (No Hedge)",
                "hedge_contracts": 0.0,
                "hedge_cost_usd": 0.0,
                "hedge_fee_usd": 0.0,
                "pnl_if_win_usd": hold_win,
                "pnl_if_loss_usd": hold_loss,
            },
            {
                "name": "Equal-Profit Lock (100%)",
                "hedge_contracts": round(h_ctr_eq, 2),
                "hedge_cost_usd": round(h_cost_eq, 2),
                "hedge_fee_usd": round(h_fee_eq, 2),
                "pnl_if_win_usd": locked_pnl_eq,
                "pnl_if_loss_usd": locked_pnl_eq,
            },
            {
                "name": "Free-Roll (Recover Stake)",
                "hedge_contracts": round(h_ctr_fr, 2),
                "hedge_cost_usd": round(h_cost_fr, 2),
                "hedge_fee_usd": round(h_fee_fr, 2),
                "pnl_if_win_usd": fr_if_orig_wins,
                "pnl_if_loss_usd": fr_if_orig_loses,
            },
            {
                "name": "Partial Lock (50%)",
                "hedge_contracts": round(h_ctr_half, 2),
                "hedge_cost_usd": round(h_cost_half, 2),
                "hedge_fee_usd": round(h_fee_half, 2),
                "pnl_if_win_usd": half_if_orig_wins,
                "pnl_if_loss_usd": half_if_orig_loses,
            },
        ],
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 2. Strategy Evaluator shared by Monte Carlo Simulator & Real Backtester
# ---------------------------------------------------------------------------

def _eval_strategies_on_path(
    path_cents: list[float],
    win: bool,
    entry_c: float,
    stake_usd: float,
    hedge_trigger_c: float,
    sl_cents: float,
    venue: str,
    fee_mode: str,
    dip_trigger_c: float | None = None,
    *,
    fee_multiplier: float = 1.0,
    has_maker_fee: bool | None = None,
    series: str | None = None,
    stop_loss_is_taker: bool = True,
) -> dict[str, float]:
    """
    Evaluate 5 hedging strategies on a single in-game price path (in cents):
      1. hold:         hold to settlement
      2. equal_lock:   buy 100% opposite once price >= entry + hedge_trigger_c
      3. free_roll:    buy enough opposite to break even on a loss once price >= entry + hedge_trigger_c
      4. stop_loss:    exit/hedge 100% opposite if price <= entry - sl_cents
      5. ladder_50_50: hedge 50% at +hedge_trigger_c, remaining 50% at +2*hedge_trigger_c (else settle)
    If dip_trigger_c is provided, strategy waits for path <= dip_trigger_c before entering at dip_trigger_c.
    """
    start_idx = 0
    actual_entry_c = entry_c
    if dip_trigger_c is not None:
        entered = None
        for i, px in enumerate(path_cents):
            if px <= dip_trigger_c:
                entered = i
                actual_entry_c = dip_trigger_c
                break
        if entered is None:
            return {"filled": 0.0}
        start_idx = entered + 1

    def _leg_fee(qty: float, price: float, mode: str | None = None) -> float:
        return _fee(
            venue,
            qty,
            price,
            mode or fee_mode,
            fee_multiplier=fee_multiplier,
            has_maker_fee=has_maker_fee,
            series=series,
        )

    entry_p = actual_entry_c / 100.0
    contracts = stake_usd / entry_p
    fee_in = _leg_fee(contracts, entry_p)
    total_in = stake_usd + fee_in
    settle_win = 1.0 if win else 0.0

    # 1. Hold
    pnl_hold = (contracts * settle_win) - total_in

    # Track triggers after entry
    tp1 = min(98.0, actual_entry_c + hedge_trigger_c)
    tp2 = min(99.0, actual_entry_c + 2.0 * hedge_trigger_c)
    sl_px = max(1.0, actual_entry_c - sl_cents) if sl_cents > 0 else -1.0

    hit_tp1_px: float | None = None
    hit_tp2_px: float | None = None
    hit_sl_px: float | None = None
    for px in path_cents[start_idx:]:
        if hit_tp1_px is None and px >= tp1:
            hit_tp1_px = px
        if hit_tp2_px is None and px >= tp2:
            hit_tp2_px = px
        if hit_sl_px is None and sl_px > 0 and px <= sl_px:
            hit_sl_px = px

    # 2. Equal-Profit Lock (100% opposite at tp1)
    if hit_tp1_px is not None:
        opp_p = max(0.01, min(0.99, 1.0 - hit_tp1_px / 100.0))
        h_fee = _leg_fee(contracts, opp_p)
        pnl_equal = contracts - total_in - (contracts * opp_p) - h_fee
    else:
        pnl_equal = pnl_hold

    # 3. Free-Roll (recover total_in if loss, at tp1)
    if hit_tp1_px is not None:
        opp_p = max(0.01, min(0.99, 1.0 - hit_tp1_px / 100.0))
        per_ctr = max(0.01, 1.0 - opp_p - _leg_fee(1.0, opp_p))
        h_ctr = min(contracts, total_in / per_ctr)
        h_fee = _leg_fee(h_ctr, opp_p)
        pnl_free = (contracts * settle_win) + (h_ctr * (1.0 - settle_win)) - total_in - (h_ctr * opp_p) - h_fee
    else:
        pnl_free = pnl_hold

    # 4. Stop-Loss Bailout (crosses spread -> taker fee when stop_loss_is_taker=True)
    if hit_sl_px is not None:
        opp_p = max(0.01, min(0.99, 1.0 - hit_sl_px / 100.0))
        sl_mode = "taker" if stop_loss_is_taker else fee_mode
        h_fee = _leg_fee(contracts, opp_p, mode=sl_mode)
        pnl_sl = contracts - total_in - (contracts * opp_p) - h_fee
    else:
        pnl_sl = pnl_hold

    # 5. Ladder 50/50 (hedge 50% at tp1, 50% at tp2)
    h1_ctr = 0.0
    h1_cost = 0.0
    h2_ctr = 0.0
    h2_cost = 0.0
    if hit_tp1_px is not None:
        opp1 = max(0.01, min(0.99, 1.0 - hit_tp1_px / 100.0))
        h1_ctr = contracts * 0.5
        h1_cost = h1_ctr * opp1 + _leg_fee(h1_ctr, opp1)
    if hit_tp2_px is not None:
        opp2 = max(0.01, min(0.99, 1.0 - hit_tp2_px / 100.0))
        h2_ctr = contracts * 0.5
        h2_cost = h2_ctr * opp2 + _leg_fee(h2_ctr, opp2)
    pnl_ladder = (contracts * settle_win) + ((h1_ctr + h2_ctr) * (1.0 - settle_win)) - total_in - h1_cost - h2_cost

    return {
        "filled": 1.0,
        "hold": pnl_hold,
        "equal_lock": pnl_equal,
        "free_roll": pnl_free,
        "stop_loss": pnl_sl,
        "ladder_50_50": pnl_ladder,
        "hit_tp1": 1.0 if hit_tp1_px is not None else 0.0,
        "hit_tp2": 1.0 if hit_tp2_px is not None else 0.0,
        "hit_sl": 1.0 if hit_sl_px is not None else 0.0,
    }


def _summarize_strategies(rows: list[dict[str, float]], stake_usd: float) -> list[dict[str, Any]]:
    labels = {
        "hold": "Hold to Settlement",
        "equal_lock": "Equal-Profit Lock (100%)",
        "free_roll": "Free-Roll (Recover Stake)",
        "stop_loss": "Stop-Loss Bailout",
        "ladder_50_50": "Ladder Hedge (50/50)",
    }
    n = len(rows)
    out: list[dict[str, Any]] = []
    for key, name in labels.items():
        vals = [r[key] for r in rows]
        if not vals:
            out.append({"key": key, "strategy": name, "trades": 0, "net_pnl_usd": 0.0, "ev_per_trade_usd": 0.0, "roi_pct": 0.0, "win_rate_pct": 0.0, "max_drawdown_usd": 0.0, "sharpe_like": 0.0})
            continue
        tot = sum(vals)
        mean = tot / n
        wins = sum(1 for v in vals if v > 0.01)
        var = sum((v - mean) ** 2 for v in vals) / max(1, n)
        std = math.sqrt(var)
        eq = 0.0
        peak = 0.0
        mdd = 0.0
        for v in vals:
            eq += v
            peak = max(peak, eq)
            mdd = max(mdd, peak - eq)
        out.append({
            "key": key,
            "strategy": name,
            "trades": n,
            "net_pnl_usd": round(tot, 2),
            "ev_per_trade_usd": round(mean, 2),
            "roi_pct": round((tot / (n * stake_usd)) * 100.0, 2),
            "win_rate_pct": round((wins / n) * 100.0, 1),
            "max_drawdown_usd": round(mdd, 2),
            "worst_trade_usd": round(min(vals), 2),
            "best_trade_usd": round(max(vals), 2),
            "sharpe_like": round(mean / std, 3) if std > 0 else 0.0,
        })
    out.sort(key=lambda x: (x["sharpe_like"], x["ev_per_trade_usd"]), reverse=True)
    return out


# ---------------------------------------------------------------------------
# 3. Monte Carlo Full-Game Dip & Hedging Strategy Simulator
# ---------------------------------------------------------------------------

@router.get("/simulate/hedge-strategies")
async def simulate_hedge_strategies(
    pregame_cents: float = Query(58.0, ge=10.0, le=90.0),
    entry_mode: str = Query("dip", pattern="^(pregame|dip)$"),
    dip_cents: float = Query(10.0, ge=2.0, le=35.0),
    hedge_trigger_cents: float = Query(10.0, ge=3.0, le=40.0),
    sl_cents: float = Query(12.0, ge=0.0, le=50.0),
    stake_usd: float = Query(25.0, ge=1.0, le=500.0),
    venue: str = Query("kalshi", pattern="^(kalshi|polymarket_us)$"),
    fee_mode: str = Query("maker", pattern="^(maker|taker)$"),
    series: str = Query("KXNBAGAME", description="Kalshi series ticker for fee schedule"),
    paths: int = Query(1000, ge=200, le=3000),
    vol_per_step: float = Query(0.22, ge=0.05, le=0.55),
    edge_cents: float = Query(0.0, ge=-15.0, le=15.0, description="True probability edge over market price in cents"),
    seed: int = Query(42),
) -> dict[str, Any]:
    """Compare 5 hedging strategies across identical driftless logit martingale game paths."""
    import random

    rng = random.Random(seed)
    p0 = pregame_cents / 100.0
    p_true_0 = max(0.01, min(0.99, (pregame_cents + edge_cents) / 100.0))
    edge_logit = _logit(p_true_0) - _logit(p0)
    dip_trigger_c = max(2.0, pregame_cents - dip_cents) if entry_mode == "dip" else None
    steps = 48  # ~48 3-minute decision intervals throughout a game
    has_mf = infer_series_maker_fee(series) if venue == "kalshi" else False

    filled_rows: list[dict[str, float]] = []
    for _ in range(paths):
        x = _logit(p0)
        path_c: list[float] = []
        for s in range(steps):
            scale = vol_per_step * (1.0 - 0.35 * (s / steps))
            x += rng.gauss(0.0, scale)
            path_c.append(_sigmoid(x) * 100.0)
        # Draw settlement strictly from terminal probability (no hindsight drift leak)
        win = rng.random() < _sigmoid(x + edge_logit)
        res = _eval_strategies_on_path(
            path_c,
            win,
            pregame_cents,
            stake_usd,
            hedge_trigger_cents,
            sl_cents,
            venue,
            fee_mode,
            dip_trigger_c,
            has_maker_fee=has_mf,
            series=series,
        )
        if res.get("filled", 0.0) > 0:
            filled_rows.append(res)

    summary = _summarize_strategies(filled_rows, stake_usd)
    n_fill = len(filled_rows)
    tp1_rate = round((sum(r["hit_tp1"] for r in filled_rows) / n_fill) * 100.0, 1) if n_fill else 0.0
    tp2_rate = round((sum(r["hit_tp2"] for r in filled_rows) / n_fill) * 100.0, 1) if n_fill else 0.0
    sl_rate = round((sum(r["hit_sl"] for r in filled_rows) / n_fill) * 100.0, 1) if n_fill else 0.0

    return {
        "ok": True,
        "mode": "monte_carlo",
        "paths": paths,
        "filled_paths": n_fill,
        "fill_rate_pct": round((n_fill / paths) * 100.0, 1),
        "params": {
            "pregame_cents": pregame_cents,
            "entry_mode": entry_mode,
            "dip_cents": dip_cents,
            "trigger_entry_cents": round(dip_trigger_c, 2) if dip_trigger_c else pregame_cents,
            "hedge_trigger_cents": hedge_trigger_cents,
            "sl_cents": sl_cents,
            "stake_usd": stake_usd,
            "edge_cents": edge_cents,
            "venue": venue,
            "fee_mode": fee_mode,
        },
        "trigger_rates_pct": {
            "hit_hedge_tp1": tp1_rate,
            "hit_hedge_tp2": tp2_rate,
            "hit_stop_loss": sl_rate,
        },
        "best_risk_adjusted": summary[0]["strategy"] if summary else None,
        "fee_meta": fee_meta_summary(series if venue == "kalshi" else None),
        "strategies": summary,
        "note": "Driftless logit martingale simulation across all 5 strategies (zero look-ahead bias). Run /backtest/hedge-strategies for real Kalshi candlesticks.",
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 4. Real Kalshi Candlestick Backtester for the 5 Hedging Strategies
# ---------------------------------------------------------------------------

@router.get("/backtest/hedge-strategies")
async def backtest_hedge_strategies(
    series: str = Query("KXNBAGAME"),
    games: int = Query(15, ge=5, le=25),
    entry_mode: str = Query("dip", pattern="^(pregame|dip)$"),
    dip_cents: float = Query(10.0, ge=2.0, le=35.0),
    hedge_trigger_cents: float = Query(10.0, ge=3.0, le=40.0),
    sl_cents: float = Query(12.0, ge=0.0, le=50.0),
    stake_usd: float = Query(25.0, ge=1.0, le=500.0),
    fee_mode: str = Query("maker", pattern="^(maker|taker)$"),
) -> dict[str, Any]:
    """Replay settled Kalshi v2 1-minute candlesticks to compare all 5 hedging strategies."""
    ser = series.strip().upper()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        fee_info, r = await asyncio.gather(
            _get_series_fee_info(client, ser),
            client.get(
                f"{KALSHI_BASE}/markets",
                params={"series_ticker": ser, "status": "settled", "limit": 100},
            ),
        )
        if r.status_code != 200:
            return {"ok": False, "error": f"Kalshi HTTP {r.status_code}", "strategies": []}
        raw_mkts = r.json().get("markets") or []
        fm = float(fee_info.get("fee_multiplier") or 1.0)
        has_mf = bool(fee_info.get("has_maker_fee"))

        seen: set[str] = set()
        candidates: list[dict[str, Any]] = []
        for m in raw_mkts:
            ev = str(m.get("event_ticker") or m.get("ticker") or "")
            res = str(m.get("result") or "").lower()
            if res not in ("yes", "no") or ev in seen:
                continue
            seen.add(ev)
            candidates.append(m)
            if len(candidates) >= games:
                break

        async def _replay(m: dict[str, Any]) -> dict[str, Any] | None:
            tk = str(m.get("ticker") or "")
            close_ts = _parse_iso_ts(m.get("close_time") or m.get("expiration_time")) or int(time.time())
            start_ts = close_ts - 6 * 3600
            try:
                cr = await client.get(
                    f"{KALSHI_BASE}/series/{ser}/markets/{tk}/candlesticks",
                    params={"start_ts": start_ts, "end_ts": close_ts, "period_interval": 1},
                )
                if cr.status_code != 200:
                    return None
                candles = cr.json().get("candlesticks") or []
                path_c: list[float] = []
                for c in candles:
                    px = c.get("price") or {}
                    yb = c.get("yes_bid") or {}
                    val = _to_cents(px.get("close_dollars") or yb.get("close_dollars"))
                    if val is not None and 0 < val < 100:
                        path_c.append(val)
                if len(path_c) < 20:
                    return None
                open_c = path_c[0]
                if open_c < 20 or open_c > 88:
                    return None
                dip_trig = max(2.0, open_c - dip_cents) if entry_mode == "dip" else None
                res_s = _eval_strategies_on_path(
                    path_c,
                    str(m.get("result") or "").lower() == "yes",
                    open_c,
                    stake_usd,
                    hedge_trigger_cents,
                    sl_cents,
                    "kalshi",
                    fee_mode,
                    dip_trig,
                    fee_multiplier=fm,
                    has_maker_fee=has_mf,
                    series=ser,
                )
                if res_s.get("filled", 0.0) <= 0:
                    return None
                return res_s
            except Exception:
                return None

        results = await asyncio.gather(*[_replay(m) for m in candidates])

    filled_rows = [x for x in results if x is not None]
    summary = _summarize_strategies(filled_rows, stake_usd)
    return {
        "ok": True,
        "mode": "historical_kalshi_1m",
        "series": ser,
        "games_requested": games,
        "filled_games": len(filled_rows),
        "params": {
            "entry_mode": entry_mode,
            "dip_cents": dip_cents,
            "hedge_trigger_cents": hedge_trigger_cents,
            "sl_cents": sl_cents,
            "stake_usd": stake_usd,
            "fee_mode": fee_mode,
        },
        "best_risk_adjusted": summary[0]["strategy"] if summary else None,
        "fee_meta": fee_meta_summary(ser, fee_info),
        "strategies": summary,
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 5. Sharp Consensus +EV Scanner (Reference Feed -> Kalshi v2 Execution)
# ---------------------------------------------------------------------------

_ODDS_SPORT_TO_KALSHI = {
    "basketball_nba": "KXNBAGAME",
    "icehockey_nhl": "KXNHLGAME",
    "americanfootball_nfl": "KXNFLGAME",
    "basketball_ncaab": "KXNCAAMBGAME",
    "americanfootball_ncaaf": "KXNCAAFGAME",
}


def _american_to_implied(odds: float) -> float:
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return abs(odds) / (abs(odds) + 100.0)


def _norm_team(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def _quarter_kelly(fair_p: float, eff_cost: float, bankroll: float = 1000.0, cap_usd: float = 50.0) -> float:
    if eff_cost <= 0.01 or eff_cost >= 0.99 or fair_p <= eff_cost:
        return 0.0
    b = (1.0 - eff_cost) / eff_cost
    q = 1.0 - fair_p
    fk = (b * fair_p - q) / b
    if fk <= 0:
        return 0.0
    return round(min(cap_usd, bankroll * fk * 0.25), 2)


def _team_matches(sub_label: str, full_name: str) -> bool:
    """Match a Kalshi side label (e.g., 'Los Angeles C', 'Toronto') to a full team name without collisions."""
    sub_n = _norm_team(sub_label)
    full_n = _norm_team(full_name)
    if not sub_n or not full_n:
        return False
    if sub_n == full_n:
        return True

    # Disambiguate multi-team cities where Kalshi appends a 1-letter nickname suffix (e.g. "Los Angeles C")
    s_toks = sub_n.split()
    f_toks = full_n.split()
    if len(s_toks) >= 2 and len(s_toks[-1]) == 1:
        city = " ".join(s_toks[:-1])
        initial = s_toks[-1]
        if full_n.startswith(city + " ") and f_toks[-1].startswith(initial):
            return True
        return False

    # Reject ambiguous bare city names when a nickname isn't given
    if sub_n in ("los angeles", "new york", "chicago", "miami", "dallas"):
        return False

    return sub_n in full_n or full_n in sub_n


def _kalshi_event_date(ev_ticker: str, ev_obj: dict[str, Any]):
    """Parse YYMMMDD game date from Kalshi event ticker (e.g. KXNBAGAME-26DEC23CLEWAS -> 2026-12-23)."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", ev_ticker.upper())
    if m:
        yy, mon_s, dd = m.groups()
        try:
            return datetime.strptime(f"20{yy}{mon_s}{dd}", "%Y%b%d").date()
        except ValueError:
            pass
    for field in ("strike_date", "expected_expiration_time", "close_time"):
        ts = _parse_iso_ts(ev_obj.get(field))
        if ts:
            return datetime.fromtimestamp(ts, tz=timezone.utc).date()
    return None


@router.get("/scanner/ev")
async def scan_plus_ev(
    sport: str = Query("basketball_nba", description="The Odds API sport key"),
    min_ev_pct: float = Query(1.0, ge=-5.0, le=50.0),
    bankroll_usd: float = Query(1000.0, ge=50.0, le=100000.0),
    max_cap_usd: float = Query(50.0, ge=5.0, le=5000.0),
) -> dict[str, Any]:
    """
    Use live sharp consensus odds (ODDS_API_KEY env var; never echoed) as fair-value
    reference ONLY and scan live Kalshi v2 game markets for fee-adjusted +EV edges.
    Matches strictly on (both teams + game date within +/-1 day) to prevent cross-date
    or multi-team city collisions.
    """
    api_key = os.getenv("ODDS_API_KEY", "").strip()
    if not api_key:
        return {"ok": False, "error": "ODDS_API_KEY not configured on proxy.", "edges": []}

    k_series = _ODDS_SPORT_TO_KALSHI.get(sport.lower(), "KXNBAGAME")

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        r_odds, r_k, fee_info = await asyncio.gather(
            client.get(
                f"{ODDS_API_BASE}/sports/{sport}/odds",
                params={"apiKey": api_key, "regions": "us,eu", "markets": "h2h", "oddsFormat": "american"},
            ),
            client.get(
                f"{KALSHI_BASE}/events",
                params={"series_ticker": k_series, "status": "open", "with_nested_markets": "true", "limit": 50},
            ),
            _get_series_fee_info(client, k_series),
        )

    if r_odds.status_code != 200:
        return {"ok": False, "error": f"Reference feed HTTP {r_odds.status_code}", "edges": []}
    if r_k.status_code != 200:
        return {"ok": False, "error": f"Kalshi HTTP {r_k.status_code}", "edges": []}

    sharp_events = r_odds.json() or []
    k_events = (r_k.json() or {}).get("events") or []

    # Build structured sharp matchup records keyed by (both teams, UTC game date)
    ref_matchups: list[dict[str, Any]] = []
    for ev in sharp_events:
        bms = ev.get("bookmakers") or []
        pinn = next((b for b in bms if b.get("key") == "pinnacle"), None)
        sources = [pinn] if pinn else bms[:5]
        acc: dict[str, list[float]] = {}
        for bm in sources:
            h2h = next((m for m in (bm.get("markets") or []) if m.get("key") == "h2h"), None)
            if not h2h:
                continue
            outs = h2h.get("outcomes") or []
            if len(outs) != 2:
                continue
            p0 = _american_to_implied(float(outs[0]["price"]))
            p1 = _american_to_implied(float(outs[1]["price"]))
            tot = p0 + p1
            if tot <= 0:
                continue
            acc.setdefault(str(outs[0]["name"]), []).append(p0 / tot)
            acc.setdefault(str(outs[1]["name"]), []).append(p1 / tot)
        if len(acc) != 2:
            continue
        commence_ts = _parse_iso_ts(ev.get("commence_time"))
        ref_date = datetime.fromtimestamp(commence_ts, tz=timezone.utc).date() if commence_ts else None
        team_probs = {tn: sum(plist) / len(plist) for tn, plist in acc.items()}
        book_cnt = max(len(v) for v in acc.values())
        ref_matchups.append({
            "date": ref_date,
            "teams": team_probs,
            "source": "pinnacle_ref" if pinn else f"consensus_{book_cnt}b",
            "matchup": f"{ev.get('away_team', '')} @ {ev.get('home_team', '')}",
        })

    edges: list[dict[str, Any]] = []
    matched_events = 0
    for ev in k_events:
        ev_ticker = str(ev.get("event_ticker") or "")
        ev_title = str(ev.get("title") or "")
        k_date = _kalshi_event_date(ev_ticker, ev)
        open_mkts = [
            m for m in (ev.get("markets") or [])
            if str(m.get("status") or "").lower() in ("open", "active", "")
            and str(m.get("yes_sub_title") or "").strip()
        ]
        if len(open_mkts) != 2 or k_date is None:
            continue

        s0 = str(open_mkts[0].get("yes_sub_title") or "").strip()
        s1 = str(open_mkts[1].get("yes_sub_title") or "").strip()

        # Find unique reference matchup matching BOTH teams AND date within +/-1 day
        matched_ref = None
        matched_probs: dict[str, float] = {}
        for ref in ref_matchups:
            if ref["date"] is None or abs((k_date - ref["date"]).days) > 1:
                continue
            r_names = list(ref["teams"].keys())
            if _team_matches(s0, r_names[0]) and _team_matches(s1, r_names[1]):
                matched_ref = ref
                matched_probs = {s0: ref["teams"][r_names[0]], s1: ref["teams"][r_names[1]]}
                break
            if _team_matches(s0, r_names[1]) and _team_matches(s1, r_names[0]):
                matched_ref = ref
                matched_probs = {s0: ref["teams"][r_names[1]], s1: ref["teams"][r_names[0]]}
                break

        if not matched_ref:
            continue
        matched_events += 1

        for m in open_mkts:
            tk = str(m.get("ticker") or "")
            sub = str(m.get("yes_sub_title") or "").strip()
            ya = _to_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
            yb = _to_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
            if ya is None or ya <= 1 or ya >= 99:
                continue

            fair_p = matched_probs[sub]
            ask_p = ya / 100.0
            bid_p = (yb / 100.0) if (yb is not None and 0 < yb < 100) else max(0.01, ask_p - 0.02)
            fee_mult = float(fee_info.get("fee_multiplier") or 1.0)
            has_maker_fee = bool(fee_info.get("has_maker_fee"))
            fee_taker_1 = _kalshi_taker_fee_scaled(1.0, ask_p, fee_mult)
            fee_maker_1 = _kalshi_maker_fee_scaled(1.0, bid_p, fee_mult, has_maker_fee)
            eff_taker = ask_p + fee_taker_1
            eff_maker = bid_p + fee_maker_1
            ev_taker_pct = ((fair_p - eff_taker) / eff_taker) * 100.0
            ev_maker_pct = ((fair_p - eff_maker) / eff_maker) * 100.0
            if max(ev_taker_pct, ev_maker_pct) < min_ev_pct:
                continue

            edges.append({
                "ticker": tk,
                "event_title": ev_title,
                "side_label": sub,
                "venue": "kalshi",
                "fair_prob_cents": round(fair_p * 100.0, 1),
                "yes_bid_cents": yb,
                "yes_ask_cents": ya,
                "fee_type": fee_info["fee_type"],
                "fee_multiplier": fee_mult,
                "has_maker_fee": has_maker_fee,
                "est_taker_fee_cents": round(fee_taker_1 * 100.0, 2),
                "est_maker_fee_cents": round(fee_maker_1 * 100.0, 2),
                "ev_taker_roi_pct": round(ev_taker_pct, 2),
                "ev_maker_roi_pct": round(ev_maker_pct, 2),
                "quarter_kelly_taker_usd": _quarter_kelly(fair_p, eff_taker, bankroll_usd, max_cap_usd),
                "quarter_kelly_maker_usd": _quarter_kelly(fair_p, eff_maker, bankroll_usd, max_cap_usd),
                "ref_source": matched_ref["source"],
                "ref_matchup": matched_ref["matchup"],
                "ref_date": str(matched_ref["date"]),
                "kalshi_date": str(k_date),
                "signal": "TAKER_PLUS_EV" if ev_taker_pct >= 1.5 else "MAKER_PLUS_EV",
            })

    edges.sort(key=lambda x: (x["ev_taker_roi_pct"], x["ev_maker_roi_pct"]), reverse=True)
    return {
        "ok": True,
        "sport": sport,
        "kalshi_series": k_series,
        "fee_info": fee_info,
        "reference_events": len(sharp_events),
        "kalshi_events_scanned": len(k_events),
        "matched_events": matched_events,
        "edges_found": len(edges),
        "edges": edges[:25],
        "note": "Strict opponent+date (+/-1d) matching with live per-series Kalshi maker/taker fees. Reference odds used strictly for fair-value devig; execution stays Kalshi v2 / Polymarket US only (paper mode).",
        "timestamp": int(time.time()),
    }
