"""
FlatLine Pro v8.7 — Zero-Key Prop & Crypto Backtester
Simulates flat-stake Kalshi-fee-adjusted strategies on live recent data:
  1) GET /backtest/prop    — NBA & NHL player prop hit-rate P/L, ROI, max DD & equity curve
  2) GET /backtest/crypto  — CoinGecko dip-buy / take-profit / stop-loss backtest (BTC/ETH/SOL/XRP/DOGE)
Strictly paper/simulation only; zero API keys, zero parlays/combos.
"""

from __future__ import annotations

import time
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query

from hit_rate_gate_v8_6 import (
    ESPN_NBA_GAMELOG,
    ESPN_SEARCH_URL,
    HEADERS,
    HTTP_TIMEOUT,
    NBA_COMBO_MAP,
    NBA_SINGLE_MAP,
    NHL_API_BASE,
    NHL_SEARCH_URL,
    NHL_STAT_MAP,
    _parse_stat_val,
)

router = APIRouter(tags=["flatline-v8-7-backtester"])

COINGECKO_CHART_URL = "https://api.coingecko.com/api/v3/coins/{coin_id}/market_chart"
COINGECKO_IDS: dict[str, str] = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "XRP": "ripple",
    "DOGE": "dogecoin",
}

_BT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
CACHE_TTL_SEC = 180.0


def _kalshi_fee_usd(
    contracts: float,
    price_dollars: float,
    fee_mode: str,
    sport: str | None = None,
) -> float:
    from fee_engine import compute_venue_fee_usd

    p = max(0.01, min(0.99, price_dollars))
    series = "KXNBAPTS" if (sport or "").lower() == "nba" else ("KXNHLPTS" if (sport or "").lower() == "nhl" else None)
    return compute_venue_fee_usd("kalshi", contracts, p, fee_mode, series=series)


def _max_drawdown(equity: list[float]) -> float:
    peak = equity[0] if equity else 0.0
    max_dd = 0.0
    for val in equity:
        if val > peak:
            peak = val
        dd = peak - val
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 2)


@router.get("/backtest/prop")
async def backtest_prop(
    sport: Literal["nba", "nhl"] = Query("nba"),
    name: str = Query(..., min_length=2),
    stat: str = Query("pts"),
    line: float = Query(24.5),
    side: Literal["over", "under"] = Query("over"),
    entry_cents: float = Query(50.0, ge=5.0, le=95.0),
    stake_usd: float = Query(10.0, ge=1.0, le=500.0),
    fee_mode: Literal["taker", "maker"] = Query("taker"),
    lookback: int = Query(15, ge=3, le=40),
) -> dict[str, Any]:
    """Backtest flat-stake Kalshi binary prop trades across recent NBA or NHL game logs."""
    ck = f"bt_prop|{sport}|{name.strip().lower()}|{stat.strip().lower()}|{line}|{side}|{entry_cents}|{stake_usd}|{fee_mode}|{lookback}"
    hit = _BT_CACHE.get(ck)
    if hit and (time.monotonic() - hit[0]) < CACHE_TTL_SEC:
        out = dict(hit[1])
        out["cached"] = True
        return out

    rows: list[dict[str, Any]] = []
    player_name = name.strip()

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        if sport == "nhl":
            stat_key = NHL_STAT_MAP.get(stat.strip().lower().replace("_", "").replace(" ", ""))
            if not stat_key:
                raise HTTPException(status_code=400, detail=f"Unsupported NHL stat '{stat}'.")
            sr = await client.get(NHL_SEARCH_URL, params={"culture": "en-us", "limit": 8, "q": name.strip()})
            if sr.status_code != 200 or not (sr.json() or []):
                raise HTTPException(status_code=404, detail=f"NHL player '{name}' not found.")
            hits = sr.json()
            hits.sort(key=lambda p: (bool(p.get("active")), str(p.get("name") or "").lower() == name.strip().lower()), reverse=True)
            player = hits[0]
            player_name = str(player.get("name") or name)
            gl_resp = await client.get(f"{NHL_API_BASE}/player/{player.get('playerId')}/game-log/now")
            if gl_resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"NHL gamelog HTTP {gl_resp.status_code}")
            for g in (gl_resp.json().get("gameLog") or [])[:lookback]:
                rows.append({
                    "date": g.get("gameDate"),
                    "opponent": g.get("opponentAbbrev"),
                    "value": _parse_stat_val(g.get(stat_key)),
                })
        else:
            key_norm = stat.strip().lower().replace("_", "").replace(" ", "").replace("+", "")
            is_combo = key_norm in NBA_COMBO_MAP
            if not is_combo and key_norm not in NBA_SINGLE_MAP:
                raise HTTPException(status_code=400, detail=f"Unsupported NBA stat '{stat}'.")
            sr = await client.get(
                ESPN_SEARCH_URL,
                params={"query": name.strip(), "limit": 5, "type": "player", "sport": "basketball", "league": "nba"},
            )
            items = (sr.json().get("items") or []) if sr.status_code == 200 else []
            if not items:
                raise HTTPException(status_code=404, detail=f"NBA player '{name}' not found.")
            items.sort(key=lambda p: str(p.get("displayName") or "").lower() == name.strip().lower(), reverse=True)
            player = items[0]
            player_name = str(player.get("displayName") or name)
            gl_resp = await client.get(ESPN_NBA_GAMELOG.format(athlete_id=player.get("id")))
            if gl_resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"ESPN NBA gamelog HTTP {gl_resp.status_code}")
            gl_json = gl_resp.json()
            col_names: list[str] = gl_json.get("names") or []
            idx_map = {n: i for i, n in enumerate(col_names)}
            events_meta = gl_json.get("events") or {}
            target_cols = NBA_COMBO_MAP[key_norm] if is_combo else [NBA_SINGLE_MAP[key_norm]]
            target_idxs = [idx_map[c] for c in target_cols if c in idx_map]
            all_evs = [
                ev
                for st in (gl_json.get("seasonTypes") or [])
                for cat in (st.get("categories") or [])
                for ev in (cat.get("events") or [])
            ]
            all_evs.sort(key=lambda ev: str((events_meta.get(str(ev.get("eventId") or "")) or {}).get("gameDate") or ""), reverse=True)
            for ev in all_evs[:lookback]:
                arr = ev.get("stats") or []
                meta = events_meta.get(str(ev.get("eventId") or "")) or {}
                rows.append({
                    "date": str(meta.get("gameDate") or "")[:10] or None,
                    "opponent": (meta.get("opponent") or {}).get("abbreviation"),
                    "value": round(sum(_parse_stat_val(arr[i]) for i in target_idxs if i < len(arr)), 2),
                })

    # Reverse to chronological order for equity curve
    rows.reverse()
    p = entry_cents / 100.0
    contracts = stake_usd / p
    fee_per_trade = _kalshi_fee_usd(contracts, p, fee_mode, sport=sport)

    wins = 0
    losses = 0
    gross_win = 0.0
    gross_loss = 0.0
    cum_pnl = 0.0
    equity = [0.0]
    trades: list[dict[str, Any]] = []

    for r in rows:
        val = r["value"]
        won = (val > line) if side == "over" else (val < line)
        pnl = (contracts - stake_usd - fee_per_trade) if won else (-stake_usd - fee_per_trade)
        if won:
            wins += 1
            gross_win += max(0.0, pnl)
        else:
            losses += 1
            gross_loss += abs(pnl)
        cum_pnl += pnl
        equity.append(round(cum_pnl, 2))
        trades.append({
            **r,
            "won": won,
            "fee_usd": round(fee_per_trade, 2),
            "pnl_usd": round(pnl, 2),
            "cum_pnl_usd": round(cum_pnl, 2),
        })

    n = len(rows)
    total_staked = round(n * stake_usd, 2)
    total_fees = round(n * fee_per_trade, 2)
    net_pnl = round(cum_pnl, 2)
    roi_pct = round((net_pnl / total_staked) * 100.0, 2) if total_staked > 0 else 0.0
    win_rate = round((wins / n) * 100.0, 1) if n > 0 else 0.0
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    breakeven_pct = round(((stake_usd + fee_per_trade) / contracts) * 100.0, 1)

    payload = {
        "cached": False,
        "mode": "simulation",
        "sport": sport,
        "player": player_name,
        "stat": stat.upper(),
        "side": side,
        "line": line,
        "entry_cents": entry_cents,
        "fee_mode": fee_mode,
        "stake_usd": stake_usd,
        "summary": {
            "games": n,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": win_rate,
            "breakeven_pct": breakeven_pct,
            "edge_vs_breakeven_pct": round(win_rate - breakeven_pct, 1),
            "total_staked_usd": total_staked,
            "total_fees_usd": total_fees,
            "net_pnl_usd": net_pnl,
            "roi_pct": roi_pct,
            "max_drawdown_usd": _max_drawdown(equity),
            "profit_factor": profit_factor,
        },
        "equity_curve": equity,
        "trades": trades,
        "timestamp": int(time.time()),
    }
    _BT_CACHE[ck] = (time.monotonic(), payload)
    return payload


@router.get("/backtest/crypto")
async def backtest_crypto(
    symbol: Literal["BTC", "ETH", "SOL", "XRP", "DOGE"] = Query("BTC"),
    days: int = Query(30, ge=7, le=90),
    dip_pct: float = Query(2.0, ge=0.5, le=15.0),
    take_profit_pct: float = Query(2.0, ge=0.5, le=20.0),
    stop_loss_pct: float = Query(2.0, ge=0.5, le=20.0),
    stake_usd: float = Query(10.0, ge=1.0, le=500.0),
) -> dict[str, Any]:
    """Backtest spot dip-buy mean-reversion rule on recent CoinGecko hourly prices."""
    ck = f"bt_crypto|{symbol}|{days}|{dip_pct}|{take_profit_pct}|{stop_loss_pct}|{stake_usd}"
    hit = _BT_CACHE.get(ck)
    if hit and (time.monotonic() - hit[0]) < CACHE_TTL_SEC:
        out = dict(hit[1])
        out["cached"] = True
        return out

    coin_id = COINGECKO_IDS[symbol]
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        resp = await client.get(
            COINGECKO_CHART_URL.format(coin_id=coin_id),
            params={"vs_currency": "usd", "days": days},
        )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"CoinGecko historical chart HTTP {resp.status_code} (may be rate-limited; retry shortly).",
            )
        prices_raw = resp.json().get("prices") or []

    if len(prices_raw) < 10:
        raise HTTPException(status_code=502, detail="Insufficient CoinGecko price bars returned.")

    bars = [(int(t), float(px)) for t, px in prices_raw if px and float(px) > 0]
    rolling_peak = bars[0][1]
    in_pos = False
    entry_px = 0.0
    entry_ts = 0
    trades: list[dict[str, Any]] = []
    wins = 0
    losses = 0
    cum_pnl = 0.0
    equity = [0.0]

    for ts, px in bars:
        if not in_pos:
            if px > rolling_peak:
                rolling_peak = px
            drop_pct = ((rolling_peak - px) / rolling_peak) * 100.0
            if drop_pct >= dip_pct:
                in_pos = True
                entry_px = px
                entry_ts = ts
        else:
            chg_pct = ((px - entry_px) / entry_px) * 100.0
            if chg_pct >= take_profit_pct or chg_pct <= -stop_loss_pct:
                pnl = round(stake_usd * (chg_pct / 100.0), 2)
                won = pnl >= 0
                if won:
                    wins += 1
                else:
                    losses += 1
                cum_pnl += pnl
                equity.append(round(cum_pnl, 2))
                trades.append({
                    "entry_ts_ms": entry_ts,
                    "exit_ts_ms": ts,
                    "entry_usd": round(entry_px, 4 if entry_px < 10 else 2),
                    "exit_usd": round(px, 4 if px < 10 else 2),
                    "return_pct": round(chg_pct, 2),
                    "reason": "TAKE_PROFIT" if chg_pct >= take_profit_pct else "STOP_LOSS",
                    "pnl_usd": pnl,
                    "cum_pnl_usd": round(cum_pnl, 2),
                })
                in_pos = False
                rolling_peak = px

    n = len(trades)
    total_staked = round(n * stake_usd, 2)
    payload = {
        "cached": False,
        "mode": "simulation",
        "source": "coingecko",
        "symbol": symbol,
        "days": days,
        "bars_scanned": len(bars),
        "rules": {
            "dip_pct": dip_pct,
            "take_profit_pct": take_profit_pct,
            "stop_loss_pct": stop_loss_pct,
            "stake_usd": stake_usd,
        },
        "summary": {
            "trades": n,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / n) * 100.0, 1) if n > 0 else 0.0,
            "net_pnl_usd": round(cum_pnl, 2),
            "roi_pct": round((cum_pnl / total_staked) * 100.0, 2) if total_staked > 0 else 0.0,
            "max_drawdown_usd": _max_drawdown(equity),
            "open_position_at_end": in_pos,
        },
        "equity_curve": equity,
        "trades": trades[-25:],
        "timestamp": int(time.time()),
    }
    _BT_CACHE[ck] = (time.monotonic(), payload)
    return payload
