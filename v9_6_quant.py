"""
FlatLine Pro v9.6 — Ticker-Connected Live Hedge Calc, Multi-Sport +EV Sweep
(NBA/NHL/NFL/CBB/CFB + 3-Way Soccer EPL/La Liga), and Crypto Digital Pricer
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

from hedge_ev_v9_4 import (
    HEADERS,
    HTTP_TIMEOUT,
    KALSHI_BASE,
    ODDS_API_BASE,
    _american_to_implied,
    _get_series_fee_info,
    _kalshi_event_date,
    _kalshi_maker_fee_scaled,
    _kalshi_taker_fee,
    _kalshi_taker_fee_scaled,
    _norm_team,
    _parse_iso_ts,
    _quarter_kelly,
    _team_matches,
    _to_cents,
)

router = APIRouter(tags=["flatline-v9-6-quant"])

_ALL_SPORT_MAP: dict[str, tuple[str, int]] = {
    "basketball_nba": ("KXNBAGAME", 2),
    "icehockey_nhl": ("KXNHLGAME", 2),
    "americanfootball_nfl": ("KXNFLGAME", 2),
    "basketball_ncaab": ("KXNCAAMBGAME", 2),
    "americanfootball_ncaaf": ("KXNCAAFGAME", 2),
    "soccer_epl": ("KXEPLGAME", 3),
    "soccer_spain_la_liga": ("KXLALIGAGAME", 3),
}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_digital_call(spot: float, strike: float, t_years: float, sigma: float) -> float:
    if spot <= 0 or strike <= 0 or t_years <= 1e-6 or sigma <= 1e-4:
        return 1.0 if spot >= strike else 0.0
    d2 = (math.log(spot / strike) - 0.5 * sigma * sigma * t_years) / (sigma * math.sqrt(t_years))
    return max(0.001, min(0.999, _norm_cdf(d2)))


def _best_book_level(levels: list[Any] | None) -> tuple[float | None, float]:
    """Extract highest bid price (cents) and total displayed contracts at top-of-book."""
    if not levels:
        return None, 0.0
    parsed: list[tuple[float, float]] = []
    for row in levels:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            try:
                p = float(row[0])
                q = float(row[1])
                px_c = p * 100.0 if p <= 1.0 else p
                if 0 < px_c < 100 and q > 0:
                    parsed.append((px_c, q))
            except (TypeError, ValueError):
                continue
    if not parsed:
        return None, 0.0
    parsed.sort(key=lambda x: x[0], reverse=True)
    best_px = parsed[0][0]
    top_qty = sum(q for p, q in parsed if abs(p - best_px) <= 0.05)
    return round(best_px, 2), round(top_qty, 2)


# ---------------------------------------------------------------------------
# 1. Ticker-Connected Live Hedge Calculator (Kalshi v2 Orderbook Depth)
# ---------------------------------------------------------------------------

@router.get("/hedge/live-calc-ticker")
async def hedge_live_calc_ticker(
    ticker: str = Query(..., description="Open Kalshi market ticker"),
    entry_cents: float = Query(..., ge=1.0, le=99.0),
    stake_usd: float = Query(25.0, ge=1.0, le=1000.0),
    side: str = Query("yes", pattern="^(yes|no)$"),
    fee_mode: str = Query("maker", pattern="^(maker|taker)$"),
) -> dict[str, Any]:
    """Pull live Kalshi v2 orderbook depth for a ticker and compute exact hedging options."""
    tk = ticker.strip().upper()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        r_m, r_ob = await asyncio.gather(
            client.get(f"{KALSHI_BASE}/markets/{tk}"),
            client.get(f"{KALSHI_BASE}/markets/{tk}/orderbook"),
        )
    if r_m.status_code != 200:
        return {"ok": False, "error": f"Kalshi market HTTP {r_m.status_code}", "ticker": tk}
    mkt = (r_m.json() or {}).get("market") or {}
    ob_raw = (r_ob.json() or {}) if r_ob.status_code == 200 else {}
    ob = ob_raw.get("orderbook_fp") or ob_raw.get("orderbook") or {}

    yes_bid_c = _to_cents(mkt.get("yes_bid_dollars") or mkt.get("yes_bid"))
    yes_ask_c = _to_cents(mkt.get("yes_ask_dollars") or mkt.get("yes_ask"))
    no_bid_c = _to_cents(mkt.get("no_bid_dollars") or mkt.get("no_bid"))
    no_ask_c = _to_cents(mkt.get("no_ask_dollars") or mkt.get("no_ask"))

    ob_yes_px, ob_yes_qty = _best_book_level(ob.get("yes_dollars") or ob.get("yes"))
    ob_no_px, ob_no_qty = _best_book_level(ob.get("no_dollars") or ob.get("no"))

    # Opposite side needed to hedge your position
    opp_side = "no" if side == "yes" else "yes"
    if opp_side == "no":
        opp_maker_c = no_bid_c if no_bid_c is not None else ob_no_px
        opp_taker_c = no_ask_c if no_ask_c is not None else ((100.0 - yes_bid_c) if yes_bid_c else None)
        opp_depth_qty = ob_no_qty
    else:
        opp_maker_c = yes_bid_c if yes_bid_c is not None else ob_yes_px
        opp_taker_c = yes_ask_c if yes_ask_c is not None else ((100.0 - no_bid_c) if no_bid_c else None)
        opp_depth_qty = ob_yes_qty

    opp_exec_c = opp_maker_c if fee_mode == "maker" else opp_taker_c
    if opp_exec_c is None or opp_exec_c <= 0 or opp_exec_c >= 100:
        return {"ok": False, "error": "No live opposite-side quote available.", "ticker": tk}

    entry_p = entry_cents / 100.0
    opp_p = opp_exec_c / 100.0
    contracts = stake_usd / entry_p
    fee_in = 0.0 if fee_mode == "maker" else _kalshi_taker_fee(contracts, entry_p)
    total_in = stake_usd + fee_in

    # Hold
    hold_win = round(contracts - total_in, 2)
    hold_loss = round(-total_in, 2)

    # Equal-Profit Lock (100%)
    h_fee_eq = 0.0 if fee_mode == "maker" else _kalshi_taker_fee(contracts, opp_p)
    h_cost_eq = contracts * opp_p
    locked_eq = round(contracts - total_in - h_cost_eq - h_fee_eq, 2)

    # Free-Roll (Recover Stake)
    per_ctr_opp = max(0.01, 1.0 - opp_p - (0.0 if fee_mode == "maker" else _kalshi_taker_fee(1.0, opp_p)))
    h_ctr_fr = min(contracts, total_in / per_ctr_opp)
    h_fee_fr = 0.0 if fee_mode == "maker" else _kalshi_taker_fee(h_ctr_fr, opp_p)
    h_cost_fr = h_ctr_fr * opp_p

    # Partial Lock (50%)
    h_ctr_50 = contracts * 0.5
    h_fee_50 = 0.0 if fee_mode == "maker" else _kalshi_taker_fee(h_ctr_50, opp_p)
    h_cost_50 = h_ctr_50 * opp_p

    return {
        "ok": True,
        "ticker": tk,
        "title": mkt.get("title") or mkt.get("yes_sub_title"),
        "your_side": side,
        "hedge_side": opp_side,
        "fee_mode": fee_mode,
        "live_book": {
            "yes_bid_cents": yes_bid_c,
            "yes_ask_cents": yes_ask_c,
            "no_bid_cents": no_bid_c,
            "no_ask_cents": no_ask_c,
            "opp_maker_cents": opp_maker_c,
            "opp_taker_cents": opp_taker_c,
            "opp_exec_cents": opp_exec_c,
            "opp_top_depth_contracts": opp_depth_qty,
            "depth_warning": opp_depth_qty > 0 and opp_depth_qty < contracts,
        },
        "position": {
            "entry_cents": entry_cents,
            "stake_usd": stake_usd,
            "contracts": round(contracts, 2),
            "entry_fee_usd": round(fee_in, 2),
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
                "hedge_contracts": round(contracts, 2),
                "hedge_cost_usd": round(h_cost_eq, 2),
                "hedge_fee_usd": round(h_fee_eq, 2),
                "pnl_if_win_usd": locked_eq,
                "pnl_if_loss_usd": locked_eq,
            },
            {
                "name": "Free-Roll (Recover Stake)",
                "hedge_contracts": round(h_ctr_fr, 2),
                "hedge_cost_usd": round(h_cost_fr, 2),
                "hedge_fee_usd": round(h_fee_fr, 2),
                "pnl_if_win_usd": round(contracts - total_in - h_cost_fr - h_fee_fr, 2),
                "pnl_if_loss_usd": round(h_ctr_fr - total_in - h_cost_fr - h_fee_fr, 2),
            },
            {
                "name": "Partial Lock (50%)",
                "hedge_contracts": round(h_ctr_50, 2),
                "hedge_cost_usd": round(h_cost_50, 2),
                "hedge_fee_usd": round(h_fee_50, 2),
                "pnl_if_win_usd": round(contracts - total_in - h_cost_50 - h_fee_50, 2),
                "pnl_if_loss_usd": round(h_ctr_50 - total_in - h_cost_50 - h_fee_50, 2),
            },
        ],
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 2. Multi-Sport +EV Sweep (2-Way + 3-Way Soccer)
# ---------------------------------------------------------------------------

def _is_tie_label(label: str) -> bool:
    ln = _norm_team(label)
    return ln in ("tie", "draw")


async def _scan_one_sport(
    client: httpx.AsyncClient,
    api_key: str,
    sport: str,
    k_series: str,
    ways: int,
    min_ev_pct: float,
    bankroll_usd: float,
    max_cap_usd: float,
) -> dict[str, Any]:
    r_odds, r_k, fee_info = await asyncio.gather(
        client.get(
            f"{ODDS_API_BASE}/sports/{sport}/odds",
            params={"apiKey": api_key, "regions": "us,eu", "markets": "h2h", "oddsFormat": "american"},
        ),
        client.get(
            f"{KALSHI_BASE}/events",
            params={"series_ticker": k_series, "status": "open", "with_nested_markets": "true", "limit": 40},
        ),
        _get_series_fee_info(client, k_series),
    )
    if r_odds.status_code != 200 or r_k.status_code != 200:
        return {"sport": sport, "series": k_series, "ok": False, "matched": 0, "edges": []}

    sharp_events = r_odds.json() or []
    k_events = (r_k.json() or {}).get("events") or []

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
            if len(outs) != ways:
                continue
            raw_ps = [_american_to_implied(float(o["price"])) for o in outs]
            tot = sum(raw_ps)
            if tot <= 0:
                continue
            for o, rp in zip(outs, raw_ps):
                acc.setdefault(str(o["name"]), []).append(rp / tot)
        if len(acc) != ways:
            continue
        ts = _parse_iso_ts(ev.get("commence_time"))
        ref_date = datetime.fromtimestamp(ts, tz=timezone.utc).date() if ts else None
        team_probs = {k: sum(v) / len(v) for k, v in acc.items()}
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
        k_date = _kalshi_event_date(ev_ticker, ev)
        open_mkts = [
            m for m in (ev.get("markets") or [])
            if str(m.get("status") or "").lower() in ("open", "active", "")
            and str(m.get("yes_sub_title") or "").strip()
        ]
        if len(open_mkts) != ways or k_date is None:
            continue

        matched_ref = None
        matched_probs: dict[str, float] = {}
        for ref in ref_matchups:
            if ref["date"] is None or abs((k_date - ref["date"]).days) > 1:
                continue
            r_names = list(ref["teams"].keys())
            if ways == 2:
                s0 = str(open_mkts[0].get("yes_sub_title") or "").strip()
                s1 = str(open_mkts[1].get("yes_sub_title") or "").strip()
                if _team_matches(s0, r_names[0]) and _team_matches(s1, r_names[1]):
                    matched_ref = ref
                    matched_probs = {s0: ref["teams"][r_names[0]], s1: ref["teams"][r_names[1]]}
                    break
                if _team_matches(s0, r_names[1]) and _team_matches(s1, r_names[0]):
                    matched_ref = ref
                    matched_probs = {s0: ref["teams"][r_names[1]], s1: ref["teams"][r_names[0]]}
                    break
            else:
                # 3-way soccer: match Tie/Draw + both team names uniquely
                used_r: set[str] = set()
                tmp: dict[str, float] = {}
                ok_all = True
                for m in open_mkts:
                    lbl = str(m.get("yes_sub_title") or "").strip()
                    found_r = None
                    for rn in r_names:
                        if rn in used_r:
                            continue
                        if (_is_tie_label(lbl) and _is_tie_label(rn)) or (
                            not _is_tie_label(lbl) and not _is_tie_label(rn) and _team_matches(lbl, rn)
                        ):
                            found_r = rn
                            break
                    if found_r is None:
                        ok_all = False
                        break
                    used_r.add(found_r)
                    tmp[lbl] = ref["teams"][found_r]
                if ok_all and len(tmp) == 3:
                    matched_ref = ref
                    matched_probs = tmp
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
            fee_t = _kalshi_taker_fee_scaled(1.0, ask_p, fee_mult)
            fee_m = _kalshi_maker_fee_scaled(1.0, bid_p, fee_mult, has_maker_fee)
            eff_taker = ask_p + fee_t
            eff_maker = bid_p + fee_m
            ev_t = ((fair_p - eff_taker) / eff_taker) * 100.0
            ev_m = ((fair_p - eff_maker) / eff_maker) * 100.0
            if max(ev_t, ev_m) < min_ev_pct:
                continue
            edges.append({
                "sport": sport,
                "series": k_series,
                "ticker": tk,
                "side_label": sub,
                "fair_prob_cents": round(fair_p * 100.0, 1),
                "yes_bid_cents": yb,
                "yes_ask_cents": ya,
                "fee_type": fee_info["fee_type"],
                "fee_multiplier": fee_mult,
                "has_maker_fee": has_maker_fee,
                "est_taker_fee_cents": round(fee_t * 100.0, 2),
                "est_maker_fee_cents": round(fee_m * 100.0, 2),
                "ev_taker_roi_pct": round(ev_t, 2),
                "ev_maker_roi_pct": round(ev_m, 2),
                "quarter_kelly_taker_usd": _quarter_kelly(fair_p, eff_taker, bankroll_usd, max_cap_usd),
                "quarter_kelly_maker_usd": _quarter_kelly(fair_p, eff_maker, bankroll_usd, max_cap_usd),
                "ref_source": matched_ref["source"],
                "ref_matchup": matched_ref["matchup"],
                "ref_date": str(matched_ref["date"]),
                "kalshi_date": str(k_date),
                "signal": "TAKER_PLUS_EV" if ev_t >= 1.0 else "MAKER_PLUS_EV",
            })

    return {"sport": sport, "series": k_series, "ok": True, "matched": matched_events, "edges": edges}


@router.get("/scanner/ev-all")
async def scan_plus_ev_all(
    min_ev_pct: float = Query(1.0, ge=-5.0, le=50.0),
    bankroll_usd: float = Query(1000.0, ge=50.0, le=100000.0),
    max_cap_usd: float = Query(50.0, ge=5.0, le=5000.0),
    sports: str = Query("basketball_nba,icehockey_nhl,americanfootball_nfl,soccer_epl,soccer_spain_la_liga"),
) -> dict[str, Any]:
    """Scan multiple 2-way & 3-way sports in one call with strict opponent+date (+/-1d) matching."""
    api_key = os.getenv("ODDS_API_KEY", "").strip()
    if not api_key:
        return {"ok": False, "error": "ODDS_API_KEY not configured on proxy.", "edges": []}

    req_sports = [s.strip().lower() for s in sports.split(",") if s.strip().lower() in _ALL_SPORT_MAP]
    if not req_sports:
        req_sports = ["basketball_nba", "icehockey_nhl", "americanfootball_nfl"]

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        res_list = await asyncio.gather(*[
            _scan_one_sport(
                client, api_key, sp, _ALL_SPORT_MAP[sp][0], _ALL_SPORT_MAP[sp][1],
                min_ev_pct, bankroll_usd, max_cap_usd
            )
            for sp in req_sports
        ])

    all_edges: list[dict[str, Any]] = []
    by_sport: dict[str, Any] = {}
    for r in res_list:
        by_sport[r["sport"]] = {"ok": r["ok"], "series": r["series"], "matched_events": r["matched"], "edges": len(r["edges"])}
        all_edges.extend(r["edges"])

    all_edges.sort(key=lambda x: (x["ev_taker_roi_pct"], x["ev_maker_roi_pct"]), reverse=True)
    return {
        "ok": True,
        "sports_scanned": by_sport,
        "total_edges": len(all_edges),
        "edges": all_edges[:40],
        "note": "Strict opponent+date (+/-1d) matching across 2-way sports & 3-way soccer. Paper mode, Kalshi v2 execution.",
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 3. Crypto Binary Fair-Value Pricer (KXBTCD / KXETHD)
# ---------------------------------------------------------------------------

_CRYPTO_MAP: dict[str, tuple[str, str, float]] = {
    "BTC": ("KXBTCD", "bitcoin", 0.35),
    "ETH": ("KXETHD", "ethereum", 0.45),
    "SOL": ("KXSOLD", "solana", 0.58),
    "XRP": ("KXXRPD", "ripple", 0.55),
    "DOGE": ("KXDOGED", "dogecoin", 0.65),
    "BNB": ("KXBNBD", "binancecoin", 0.42),
}


async def _fetch_all_crypto_spots(client: httpx.AsyncClient, symbols: list[str]) -> tuple[dict[str, float], str]:
    ids = ",".join(_CRYPTO_MAP[s][1] for s in symbols if s in _CRYPTO_MAP)
    spots: dict[str, float] = {}
    try:
        r = await client.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": ids, "vs_currencies": "usd"},
        )
        if r.status_code == 200:
            data = r.json() or {}
            for s in symbols:
                cg_id = _CRYPTO_MAP[s][1]
                px = (data.get(cg_id) or {}).get("usd")
                if px:
                    spots[s] = float(px)
            if spots:
                return spots, "coingecko"
    except Exception:
        pass
    # Fallback to Coinbase spot per symbol
    for s in symbols:
        try:
            r2 = await client.get(f"https://api.coinbase.com/v2/prices/{s}-USD/spot")
            if r2.status_code == 200:
                amt = (r2.json() or {}).get("data", {}).get("amount")
                if amt:
                    spots[s] = float(amt)
        except Exception:
            continue
    return spots, "coinbase" if spots else "unavailable"


def _parse_strike(ticker: str) -> float | None:
    m = re.search(r"-T(\d+(?:\.\d+)?)$", ticker.upper())
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_crypto_symbols(raw: str) -> tuple[list[str], list[str]]:
    """Parse ALL, a single symbol, or comma-separated symbols into (valid_deduped, invalid)."""
    text = (raw or "").strip().upper()
    if not text:
        return [], ["(empty)"]
    if text == "ALL":
        return list(_CRYPTO_MAP.keys()), []
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for part in text.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok == "ALL":
            for k in _CRYPTO_MAP:
                if k not in seen:
                    seen.add(k)
                    valid.append(k)
        elif tok in _CRYPTO_MAP:
            if tok not in seen:
                seen.add(tok)
                valid.append(tok)
        else:
            if tok not in invalid:
                invalid.append(tok)
    return valid, invalid


@router.get("/scanner/crypto-ev")
async def scan_crypto_ev(
    symbol: str = Query("ALL", description="ALL, single symbol, or comma-separated BTC,ETH,SOL,XRP,DOGE,BNB"),
    vol_annual: float | None = Query(None, ge=0.10, le=1.80, description="Override annualized volatility for all symbols"),
    min_hours: float = Query(0.5, ge=0.05, le=72.0, description="Skip ultra-short expiries under this many hours"),
    min_ev_pct: float = Query(1.0, ge=-5.0, le=50.0),
    bankroll_usd: float = Query(1000.0, ge=50.0, le=100000.0),
    max_cap_usd: float = Query(50.0, ge=5.0, le=5000.0),
) -> dict[str, Any]:
    """Price active Kalshi crypto threshold binaries (BTC/ETH/SOL/XRP/DOGE/BNB) using driftless lognormal N(d2)."""
    sym_u = symbol.strip().upper()
    symbols, invalid_syms = _parse_crypto_symbols(symbol)
    if invalid_syms or not symbols:
        bad_str = ", ".join(invalid_syms) if invalid_syms else sym_u
        return {
            "ok": False,
            "error": f"Unsupported symbol(s): {bad_str}. Use ALL or comma-separated {', '.join(_CRYPTO_MAP.keys())}.",
            "edges": [],
        }

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        spot_task = _fetch_all_crypto_spots(client, symbols)
        ev_tasks = [
            client.get(
                f"{KALSHI_BASE}/events",
                params={"series_ticker": _CRYPTO_MAP[s][0], "status": "open", "with_nested_markets": "true", "limit": 3},
            )
            for s in symbols
        ]
        fee_tasks = [_get_series_fee_info(client, _CRYPTO_MAP[s][0]) for s in symbols]
        results = await asyncio.gather(spot_task, *ev_tasks, *fee_tasks)

    spots, spot_src = results[0]
    n_sym = len(symbols)
    ev_responses = results[1:1 + n_sym]
    fee_infos = results[1 + n_sym:]
    if not spots:
        return {"ok": False, "error": "Unable to fetch live crypto spot prices.", "edges": []}

    now_ts = time.time()
    edges: list[dict[str, Any]] = []
    by_symbol: dict[str, Any] = {}
    for sym, r_ev, fee_info in zip(symbols, ev_responses, fee_infos):
        ser, _, def_vol = _CRYPTO_MAP[sym]
        spot = spots.get(sym)
        sigma = vol_annual if vol_annual is not None else def_vol
        fee_mult = float(fee_info.get("fee_multiplier") or 1.0)
        has_maker_fee = bool(fee_info.get("has_maker_fee"))
        sym_edges = 0
        if spot is None or r_ev.status_code != 200:
            by_symbol[sym] = {"series": ser, "spot_usd": spot, "vol_annual": sigma, "fee_type": fee_info["fee_type"], "edges": 0, "ok": False}
            continue

        for ev in (r_ev.json() or {}).get("events") or []:
            ev_tk = str(ev.get("event_ticker") or "")
            for m in (ev.get("markets") or []):
                if str(m.get("status") or "").lower() not in ("open", "active"):
                    continue
                tk = str(m.get("ticker") or "")
                strike = _parse_strike(tk)
                yb = _to_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
                ya = _to_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
                close_ts = _parse_iso_ts(m.get("close_time") or m.get("expiration_time"))
                if strike is None or yb is None or ya is None or close_ts is None:
                    continue
                if yb <= 5 or ya >= 95 or (ya - yb) > 8:
                    continue
                rem_sec = close_ts - now_ts
                if rem_sec <= min_hours * 3600.0:
                    continue
                t_years = rem_sec / (365.0 * 86400.0)
                fair_p = _bs_digital_call(spot, strike, t_years, sigma)
                ask_p = ya / 100.0
                bid_p = yb / 100.0
                fee_t = _kalshi_taker_fee_scaled(1.0, ask_p, fee_mult)
                fee_m = _kalshi_maker_fee_scaled(1.0, bid_p, fee_mult, has_maker_fee)
                eff_taker = ask_p + fee_t
                eff_maker = bid_p + fee_m
                ev_t = ((fair_p - eff_taker) / eff_taker) * 100.0
                ev_m = ((fair_p - eff_maker) / eff_maker) * 100.0
                if max(ev_t, ev_m) < min_ev_pct:
                    continue
                vol_fp = float(m.get("volume_fp") or m.get("volume") or 0)
                sym_edges += 1
                edges.append({
                    "symbol": sym,
                    "series": ser,
                    "event_ticker": ev_tk,
                    "ticker": tk,
                    "spot_usd": round(spot, 6 if spot < 1 else 2),
                    "strike": strike,
                    "vol_annual": sigma,
                    "hours_to_expiry": round(rem_sec / 3600.0, 2),
                    "fair_prob_cents": round(fair_p * 100.0, 1),
                    "yes_bid_cents": yb,
                    "yes_ask_cents": ya,
                    "spread_cents": round(ya - yb, 1),
                    "fee_type": fee_info["fee_type"],
                    "fee_multiplier": fee_mult,
                    "has_maker_fee": has_maker_fee,
                    "est_taker_fee_cents": round(fee_t * 100.0, 2),
                    "est_maker_fee_cents": round(fee_m * 100.0, 2),
                    "volume": round(vol_fp, 0),
                    "ev_taker_roi_pct": round(ev_t, 2),
                    "ev_maker_roi_pct": round(ev_m, 2),
                    "quarter_kelly_maker_usd": _quarter_kelly(fair_p, eff_maker, bankroll_usd, max_cap_usd),
                    "signal": "TAKER_PLUS_EV" if ev_t >= 1.0 else "MAKER_PLUS_EV",
                })
        by_symbol[sym] = {"series": ser, "spot_usd": round(spot, 6 if spot < 1 else 2), "vol_annual": sigma, "fee_type": fee_info["fee_type"], "edges": sym_edges, "ok": True}

    edges.sort(key=lambda x: (x["ev_taker_roi_pct"], x["ev_maker_roi_pct"]), reverse=True)
    return {
        "ok": True,
        "mode": sym_u,
        "spot_source": spot_src,
        "min_hours": min_hours,
        "by_symbol": by_symbol,
        "edges_found": len(edges),
        "edges": edges[:40],
        "note": "All 6 live Kalshi crypto threshold series (BTC/ETH/SOL/XRP/DOGE/BNB). Driftless lognormal digital call N(d2); sensitive to vol_annual.",
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 4. Closing Line Value (CLV) Snapshot Helper (v9.7)
# ---------------------------------------------------------------------------

@router.get("/scanner/clv-snapshot")
async def clv_snapshot(
    tickers: str = Query(..., description="Comma-separated Kalshi tickers (optional :entry_cents suffix, e.g. KXNBAGAME-...:47)"),
) -> dict[str, Any]:
    """Snapshot live Kalshi v2 bid/ask/mid/status/result for tracking CLV and grading open paper cards."""
    raw_items = [t.strip() for t in tickers.split(",") if t.strip()][:25]
    if not raw_items:
        return {"ok": False, "error": "Provide at least one ticker.", "snapshots": []}

    parsed_req: list[tuple[str, float | None]] = []
    for item in raw_items:
        if ":" in item:
            tk_s, ec_s = item.split(":", 1)
            try:
                parsed_req.append((tk_s.strip().upper(), float(ec_s)))
            except ValueError:
                parsed_req.append((tk_s.strip().upper(), None))
        else:
            parsed_req.append((item.upper(), None))

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        async def _one(tk: str, entry_c: float | None) -> dict[str, Any]:
            r = await client.get(f"{KALSHI_BASE}/markets/{tk}")
            if r.status_code != 200:
                return {"ticker": tk, "ok": False, "error": f"HTTP {r.status_code}"}
            m = (r.json() or {}).get("market") or {}
            yb = _to_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
            ya = _to_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
            mid = round((yb + ya) / 2.0, 2) if (yb is not None and ya is not None) else None
            clv_c = round(mid - entry_c, 2) if (mid is not None and entry_c is not None) else None
            clv_pct = round(((mid - entry_c) / entry_c) * 100.0, 2) if (clv_c is not None and entry_c and entry_c > 0) else None
            return {
                "ticker": tk,
                "ok": True,
                "status": m.get("status"),
                "result": m.get("result") or None,
                "yes_bid_cents": yb,
                "yes_ask_cents": ya,
                "mid_cents": mid,
                "entry_cents": entry_c,
                "clv_cents": clv_c,
                "clv_pct": clv_pct,
                "volume": float(m.get("volume_fp") or m.get("volume") or 0),
            }

        snaps = await asyncio.gather(*[_one(tk, ec) for tk, ec in parsed_req])

    return {
        "ok": True,
        "count": len(snaps),
        "snapshots": snaps,
        "timestamp": int(time.time()),
    }
