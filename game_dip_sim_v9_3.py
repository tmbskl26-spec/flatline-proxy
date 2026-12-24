"""
FlatLine Pro v9.3 — Historical Game-Dip Backtester & Pre-Game Monte Carlo Simulator
Zero-key endpoints using live Kalshi v2 1-minute candlesticks:
  - GET /backtest/game-dip   (replays settled game candlesticks for dip-entry / TP / SL / settlement P/L)
  - GET /simulate/game-dip   (Monte Carlo win-prob path simulator for upcoming pre-game lines)
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, Query

from fee_engine import (
    fee_meta_summary,
    infer_series_maker_fee,
    kalshi_maker_fee_usd,
    kalshi_taker_fee_usd,
)

router = APIRouter(tags=["flatline-v9-3-game-dip-sim"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
HTTP_TIMEOUT = httpx.Timeout(12.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.13"}


def _kalshi_taker_fee(contracts: float, price: float, fee_multiplier: float = 1.0) -> float:
    return kalshi_taker_fee_usd(contracts, price, fee_multiplier=fee_multiplier)


def _kalshi_maker_fee(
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


def _replay_one_game(
    candles: list[dict[str, Any]],
    result: str,
    dip_cents: float,
    tp_cents: float,
    sl_cents: float,
    stake_usd: float,
    fee_mode: str,
    min_open_cents: float,
    max_open_cents: float,
    *,
    fill_model: str = "strict",
    fee_multiplier: float = 1.0,
    has_maker_fee: bool = False,
) -> dict[str, Any] | None:
    """Replay a single game's 1-minute candlesticks for a dip-buy rule.

    fill_model='strict' requires strict trade-through (< / >) for maker fills
    and charges taker fee on STOP_LOSS market-exit bailouts.
    """
    bars: list[tuple[int, float, float, float, float]] = []
    for c in candles:
        ts = int(c.get("end_period_ts") or 0)
        px = c.get("price") or {}
        yb = c.get("yes_bid") or {}
        ya = c.get("yes_ask") or {}
        mid_close = _to_cents(px.get("close_dollars") or yb.get("close_dollars"))
        bid_hi = _to_cents(yb.get("high_dollars")) or mid_close
        bid_lo = _to_cents(yb.get("low_dollars")) or mid_close
        ask_lo = _to_cents(ya.get("low_dollars")) or mid_close
        if mid_close is None or bid_hi is None or bid_lo is None or ask_lo is None:
            continue
        if 0 < mid_close < 100:
            bars.append((ts, mid_close, bid_hi, bid_lo, ask_lo))

    if len(bars) < 20:
        return None

    open_c = bars[0][1]
    if open_c < min_open_cents or open_c > max_open_cents:
        return None

    trigger_c = round(max(2.0, open_c - dip_cents), 2)
    low_c = min(b[3] for b in bars)

    entered_idx = None
    entry_c = trigger_c
    strict = fill_model == "strict"
    for i, b in enumerate(bars):
        # Maker fills: strict requires trade-through (< trigger); touch accepts <= trigger
        check_px = b[3] if fee_mode == "maker" else b[4]
        hit = (check_px < trigger_c) if (fee_mode == "maker" and strict) else (check_px <= trigger_c)
        if hit:
            entered_idx = i
            entry_c = trigger_c if fee_mode == "maker" else min(99.0, max(1.0, b[4]))
            break

    if entered_idx is None:
        return {
            "filled": False,
            "open_c": open_c,
            "low_c": low_c,
            "trigger_c": trigger_c,
            "entry_c": None,
            "exit_c": None,
            "exit_reason": "NO_DIP",
            "hold_min": 0,
            "fees_usd": 0.0,
            "net_pnl_usd": 0.0,
        }

    tp_c = min(99.0, entry_c + tp_cents)
    sl_c = max(1.0, entry_c - sl_cents) if sl_cents > 0 else 0.0
    exit_c = 100.0 if result == "yes" else 0.0
    exit_reason = "SETTLED_WIN" if result == "yes" else "SETTLED_LOSS"
    exit_ts = bars[-1][0]

    for b in bars[entered_idx + 1:]:
        ts, _mid, bid_hi, bid_lo, _ask_lo = b
        tp_hit = (bid_hi > tp_c) if (fee_mode == "maker" and strict) else (bid_hi >= tp_c)
        if tp_hit:
            exit_c = tp_c
            exit_reason = "TAKE_PROFIT"
            exit_ts = ts
            break
        if sl_c > 0 and bid_lo <= sl_c:
            exit_c = sl_c
            exit_reason = "STOP_LOSS"
            exit_ts = ts
            break

    entry_p = entry_c / 100.0
    exit_p = exit_c / 100.0
    contracts = stake_usd / entry_p
    fee_in = (
        _kalshi_maker_fee(contracts, entry_p, fee_multiplier, has_maker_fee)
        if fee_mode == "maker"
        else _kalshi_taker_fee(contracts, entry_p, fee_multiplier)
    )
    fee_out = 0.0
    if exit_reason == "TAKE_PROFIT":
        fee_out = (
            _kalshi_maker_fee(contracts, exit_p, fee_multiplier, has_maker_fee)
            if fee_mode == "maker"
            else _kalshi_taker_fee(contracts, exit_p, fee_multiplier)
        )
    elif exit_reason == "STOP_LOSS":
        # Stop-loss exits cross the spread in strict mode -> charge taker fee
        fee_out = (
            _kalshi_taker_fee(contracts, exit_p, fee_multiplier)
            if (strict or fee_mode != "maker")
            else _kalshi_maker_fee(contracts, exit_p, fee_multiplier, has_maker_fee)
        )
    fees = round(fee_in + fee_out, 2)
    gross_pnl = contracts * (exit_p - entry_p)
    net_pnl = round(gross_pnl - fees, 2)
    hold_min = max(1, round((exit_ts - bars[entered_idx][0]) / 60.0))

    return {
        "filled": True,
        "open_c": open_c,
        "low_c": low_c,
        "trigger_c": trigger_c,
        "entry_c": round(entry_c, 2),
        "exit_c": round(exit_c, 2),
        "exit_reason": exit_reason,
        "hold_min": hold_min,
        "fees_usd": fees,
        "net_pnl_usd": net_pnl,
    }


@router.get("/backtest/game-dip")
async def backtest_game_dip(
    series: str = Query("KXNBAGAME", description="Kalshi game series ticker"),
    games: int = Query(10, ge=3, le=20),
    dip_cents: float = Query(10.0, ge=2.0, le=40.0),
    tp_cents: float = Query(8.0, ge=2.0, le=40.0),
    sl_cents: float = Query(10.0, ge=0.0, le=50.0, description="0 disables stop-loss"),
    stake_usd: float = Query(25.0, ge=1.0, le=500.0),
    fee_mode: str = Query("maker", pattern="^(maker|taker)$"),
    fill_model: str = Query("strict", pattern="^(strict|touch)$", description="strict requires trade-through + taker SL fee"),
    min_open_cents: float = Query(35.0, ge=5.0, le=90.0),
    max_open_cents: float = Query(85.0, ge=10.0, le=95.0),
) -> dict[str, Any]:
    """Replay settled Kalshi game 1-minute candlesticks for a dip-buy -> rebound rule."""
    from hedge_ev_v9_4 import _get_series_fee_info

    ser = series.strip().upper()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        fee_info, r = await asyncio.gather(
            _get_series_fee_info(client, ser),
            client.get(
                f"{KALSHI_BASE}/markets",
                params={"series_ticker": ser, "status": "settled", "limit": min(100, games * 4)},
            ),
        )
        if r.status_code != 200:
            return {"ok": False, "error": f"Kalshi markets HTTP {r.status_code}", "trades": []}
        raw_mkts = r.json().get("markets") or []
        fm = float(fee_info.get("fee_multiplier") or 1.0)
        has_mf = bool(fee_info.get("has_maker_fee"))

        # Pick unique event tickers (favor YES-settled/active side cleanly, avoid double-counting both teams)
        seen_events: set[str] = set()
        candidates: list[dict[str, Any]] = []
        for m in raw_mkts:
            ev = str(m.get("event_ticker") or m.get("ticker") or "")
            res = str(m.get("result") or "").lower()
            if res not in ("yes", "no") or ev in seen_events:
                continue
            seen_events.add(ev)
            candidates.append(m)
            if len(candidates) >= games:
                break

        async def _fetch_and_replay(m: dict[str, Any]) -> dict[str, Any] | None:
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
                rep = _replay_one_game(
                    candles,
                    str(m.get("result") or "").lower(),
                    dip_cents,
                    tp_cents,
                    sl_cents,
                    stake_usd,
                    fee_mode,
                    min_open_cents,
                    max_open_cents,
                    fill_model=fill_model,
                    fee_multiplier=fm,
                    has_maker_fee=has_mf,
                )
                if rep is None:
                    return None
                return {"ticker": tk, "title": m.get("yes_sub_title") or m.get("title") or tk, "result": m.get("result"), **rep}
            except Exception:
                return None

        results = await asyncio.gather(*[_fetch_and_replay(m) for m in candidates])

    trades = [x for x in results if x is not None]
    filled = [t for t in trades if t["filled"]]
    wins = sum(1 for t in filled if t["net_pnl_usd"] > 0)
    losses = sum(1 for t in filled if t["net_pnl_usd"] <= 0)
    total_pnl = round(sum(t["net_pnl_usd"] for t in filled), 2)
    total_fees = round(sum(t["fees_usd"] for t in filled), 2)
    total_staked = round(len(filled) * stake_usd, 2)
    roi_pct = round((total_pnl / total_staked) * 100.0, 2) if total_staked > 0 else 0.0
    avg_hold = round(sum(t["hold_min"] for t in filled) / len(filled), 1) if filled else 0.0

    # Max drawdown across filled sequence
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in filled:
        eq += t["net_pnl_usd"]
        peak = max(peak, eq)
        max_dd = max(max_dd, peak - eq)

    return {
        "ok": True,
        "series": ser,
        "fee_mode": fee_mode,
        "fill_model": fill_model,
        "fee_meta": fee_meta_summary(ser, fee_info),
        "params": {
            "dip_cents": dip_cents,
            "tp_cents": tp_cents,
            "sl_cents": sl_cents,
            "stake_usd": stake_usd,
            "games_requested": games,
        },
        "summary": {
            "games_replayed": len(trades),
            "filled_trades": len(filled),
            "fill_rate_pct": round((len(filled) / len(trades)) * 100.0, 1) if trades else 0.0,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / len(filled)) * 100.0, 1) if filled else 0.0,
            "total_staked_usd": total_staked,
            "total_fees_usd": total_fees,
            "net_pnl_usd": total_pnl,
            "roi_pct": roi_pct,
            "avg_hold_min": avg_hold,
            "max_drawdown_usd": round(max_dd, 2),
        },
        "trades": trades,
        "timestamp": int(time.time()),
    }


def _logit(p: float) -> float:
    p = max(0.005, min(0.995, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 12.0:
        return 0.9999
    if x <= -12.0:
        return 0.0001
    return 1.0 / (1.0 + math.exp(-x))


@router.get("/simulate/game-dip")
async def simulate_game_dip(
    pregame_cents: float = Query(58.0, ge=10.0, le=90.0),
    dip_cents: float = Query(10.0, ge=2.0, le=40.0),
    tp_cents: float = Query(8.0, ge=2.0, le=40.0),
    sl_cents: float = Query(10.0, ge=0.0, le=50.0),
    stake_usd: float = Query(25.0, ge=1.0, le=500.0),
    fee_mode: str = Query("maker", pattern="^(maker|taker)$"),
    series: str = Query("KXNBAGAME", description="Kalshi series ticker for maker fee schedule"),
    paths: int = Query(1000, ge=100, le=3000),
    vol_per_step: float = Query(0.22, ge=0.05, le=0.60, description="In-game logit volatility per step"),
    seed: int = Query(42),
) -> dict[str, Any]:
    """Monte Carlo win-probability simulation for an upcoming game dip-buy rule."""
    rng = random.Random(seed)
    p0 = pregame_cents / 100.0
    trigger_c = max(2.0, pregame_cents - dip_cents)
    entry_p = trigger_c / 100.0
    tp_c = min(99.0, trigger_c + tp_cents)
    sl_c = max(1.0, trigger_c - sl_cents) if sl_cents > 0 else 0.0

    steps = 48  # ~48 3-minute in-game decision windows
    fills = 0
    tp_hits = 0
    sl_hits = 0
    settled_wins = 0
    settled_losses = 0
    pnls_maker: list[float] = []
    pnls_taker: list[float] = []

    has_mf = infer_series_maker_fee(series)
    contracts = stake_usd / entry_p
    fee_in_taker = _kalshi_taker_fee(contracts, entry_p)
    fee_in_maker = _kalshi_maker_fee(contracts, entry_p, 1.0, has_mf)

    for _ in range(paths):
        # Draw true settlement from pre-game implied probability
        win = rng.random() < p0
        # Simulate in-game logit trajectory biased mildly toward final outcome
        x = _logit(p0)
        target_drift = 0.075 if win else -0.075
        entered = False
        exited = False
        exit_c = 100.0 if win else 0.0

        for step in range(steps):
            # Noise shrinks slightly near game end
            scale = vol_per_step * (1.0 - 0.35 * (step / steps))
            x += target_drift + rng.gauss(0.0, scale)
            cur_c = _sigmoid(x) * 100.0
            if not entered:
                if cur_c <= trigger_c:
                    entered = True
                    fills += 1
            else:
                if cur_c >= tp_c:
                    exit_c = tp_c
                    tp_hits += 1
                    exited = True
                    break
                if sl_c > 0 and cur_c <= sl_c:
                    exit_c = sl_c
                    sl_hits += 1
                    exited = True
                    break

        if not entered:
            continue

        if not exited:
            if win:
                settled_wins += 1
            else:
                settled_losses += 1

        exit_p = exit_c / 100.0
        gross = contracts * (exit_p - entry_p)
        fee_out_taker = _kalshi_taker_fee(contracts, exit_p) if exited else 0.0
        fee_out_maker = (
            _kalshi_taker_fee(contracts, exit_p)
            if (exited and exit_c <= sl_c and sl_c > 0)
            else (_kalshi_maker_fee(contracts, exit_p, 1.0, has_mf) if exited else 0.0)
        )
        pnls_maker.append(gross - fee_in_maker - fee_out_maker)
        pnls_taker.append(gross - fee_in_taker - fee_out_taker)

    fill_rate = (fills / paths) * 100.0
    ev_maker_fill = sum(pnls_maker) / fills if fills else 0.0
    ev_taker_fill = sum(pnls_taker) / fills if fills else 0.0
    selected_ev = ev_maker_fill if fee_mode == "maker" else ev_taker_fill
    be_rebound = (sl_cents / (tp_cents + sl_cents) * 100.0) if sl_cents > 0 else ((entry_p) * 100.0)

    return {
        "ok": True,
        "series": series.strip().upper(),
        "paths": paths,
        "fee_mode": fee_mode,
        "fee_meta": fee_meta_summary(series),
        "params": {
            "pregame_cents": pregame_cents,
            "trigger_cents": round(trigger_c, 2),
            "tp_cents": round(tp_c, 2),
            "sl_cents": round(sl_c, 2),
            "stake_usd": stake_usd,
        },
        "summary": {
            "fills": fills,
            "fill_rate_pct": round(fill_rate, 1),
            "tp_hit_pct_of_fills": round((tp_hits / fills) * 100.0, 1) if fills else 0.0,
            "sl_hit_pct_of_fills": round((sl_hits / fills) * 100.0, 1) if fills else 0.0,
            "settled_win_pct_of_fills": round((settled_wins / fills) * 100.0, 1) if fills else 0.0,
            "settled_loss_pct_of_fills": round((settled_losses / fills) * 100.0, 1) if fills else 0.0,
            "ev_per_fill_maker_usd": round(ev_maker_fill, 2),
            "ev_per_fill_taker_usd": round(ev_taker_fill, 2),
            "ev_roi_pct_selected": round((selected_ev / stake_usd) * 100.0, 2),
            "breakeven_tp_rate_pct": round(be_rebound, 1),
            "verdict": "POSITIVE_EV" if selected_ev > 0.05 else ("BREAKEVEN" if selected_ev > -0.25 else "NEGATIVE_EV"),
        },
        "note": "Model estimate using logit random walk anchored to pre-game implied probability — use historical /backtest/game-dip for real Kalshi candlesticks.",
        "timestamp": int(time.time()),
    }
