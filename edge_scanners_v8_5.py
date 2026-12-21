"""
FlatLine Pro v8.5 — Multi-Vertical Zero-Key Edge Scanners
Covers ALL major sports (NBA, NHL, NFL, CBB, CFB) + Crypto (BTC, ETH, SOL).
Strictly US-compliant (Kalshi v2 public API + CoinGecko + NHL/ESPN public feeds),
strictly paper mode, zero API keys, zero parlays/combos.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import math
import time
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query

from arb_side_guard_v8_4 import SINGLE_VENUE_EDGE, classify_volume_tier

router = APIRouter(tags=["flatline-v8-5-scanners"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
NHL_API_BASE = "https://api-web.nhle.com/v1"
COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"

HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.5"}

SERIES_BY_GROUP: dict[str, list[str]] = {
    "nba": ["KXNBAGAME"],
    "nhl": ["KXNHLGAME"],
    "nfl": ["KXNFLGAME"],
    "cbb": ["KXNCAAMBGAME"],
    "cfb": ["KXNCAAFGAME"],
    "crypto": ["KXBTC15M", "KXBTCD", "KXETHD", "KXSOL"],
}

ESPN_PATHS: dict[str, str] = {
    "nba": "basketball/nba",
    "nfl": "football/nfl",
    "cbb": "basketball/mens-college-basketball",
    "cfb": "football/college-football",
}

_BUNDLE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SLATE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CRYPTO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _kalshi_taker_fee_cents(price_cents: float) -> float:
    """Kalshi 2026 taker fee per contract in cents: ceil(0.07 * P * (1-P) * 100)."""
    p = max(0.0, min(1.0, price_cents / 100.0))
    if p <= 0.0 or p >= 1.0:
        return 0.0
    return round(0.07 * p * (1.0 - p) * 100.0, 2)


def _extract_cents(m: dict[str, Any], side: str, kind: str) -> float:
    """Read Kalshi price in cents from either *_dollars (v2 fp) or legacy cent fields."""
    dk = f"{side}_{kind}_dollars"
    ck = f"{side}_{kind}"
    if m.get(dk) is not None:
        return round(float(m[dk]) * 100.0, 2)
    return round(float(m.get(ck) or 0.0), 2)


def _extract_qty(m: dict[str, Any], field: str) -> float:
    fk = f"{field}_fp"
    if m.get(fk) is not None:
        return float(m[fk])
    return float(m.get(field) or 0.0)


@router.get("/scanner/bundles-and-makers")
async def scan_bundles_and_makers(
    group: Literal["all", "nba", "nhl", "nfl", "cbb", "cfb", "crypto"] = Query("all"),
    min_maker_spread_cents: float = Query(5.0, ge=2.0, le=30.0),
    min_maker_volume: float = Query(25.0, ge=0.0),
    limit_per_series: int = Query(50, ge=10, le=100),
) -> dict[str, Any]:
    """
    Single-venue Kalshi scanner across ALL major sports (NBA, NHL, NFL, CBB, CFB)
    and Crypto (BTC 15m/daily, ETH, SOL). Finds:
      1) BUNDLE_ARB: YES_ask + NO_ask < 100c (minus exact taker fees)
      2) WIDE_MAKER: spread >= min_maker_spread_cents with resting midpoint quote
      3) HIGH_LIQ_FLOW: top volume tight-spread markets for dip/momentum execution
    """
    cache_key = f"{group}|{min_maker_spread_cents}|{min_maker_volume}|{limit_per_series}"
    now_ts = time.monotonic()
    hit = _BUNDLE_CACHE.get(cache_key)
    if hit and (now_ts - hit[0]) < 60.0:
        out = dict(hit[1])
        out["cached"] = True
        out["cache_age_seconds"] = round(now_ts - hit[0], 1)
        return out

    groups = list(SERIES_BY_GROUP.keys()) if group == "all" else [group]
    jobs: list[tuple[str, str]] = [(g, s) for g in groups for s in SERIES_BY_GROUP[g]]

    bundles: list[dict[str, Any]] = []
    makers: list[dict[str, Any]] = []
    high_liq_flow: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    scanned_total = 0

    sem = asyncio.Semaphore(3)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        async def _fetch(g: str, st: str) -> tuple[str, str, Any]:
            async with sem:
                await asyncio.sleep(0.12)
                try:
                    r = await client.get(
                        f"{KALSHI_BASE}/markets",
                        params={"series_ticker": st, "status": "open", "limit": limit_per_series},
                    )
                    return g, st, r
                except Exception as exc:
                    return g, st, exc

        results = await asyncio.gather(*[_fetch(g, s) for g, s in jobs])

    for g, st, resp in results:
        if isinstance(resp, Exception):
            errors[st] = str(resp)
            continue
        if resp.status_code != 200:
            errors[st] = f"HTTP {resp.status_code}"
            continue
        mkts = resp.json().get("markets") or []
        scanned_total += len(mkts)
        for m in mkts:
            tk = str(m.get("ticker") or "")
            if not tk or "KXMVE" in tk.upper():
                continue
            yb = _extract_cents(m, "yes", "bid")
            ya = _extract_cents(m, "yes", "ask")
            nb = _extract_cents(m, "no", "bid")
            na = _extract_cents(m, "no", "ask")
            if ya <= 0 or ya >= 100:
                continue
            vol = _extract_qty(m, "volume")
            oi = _extract_qty(m, "open_interest")
            spread = round(ya - yb, 2) if (ya >= yb and yb >= 0) else None
            vol_meta = classify_volume_tier(max(vol, oi), spread)
            title = str(m.get("yes_sub_title") or m.get("title") or tk)[:80]

            # 1) Single-venue bundle check: buy YES + buy NO < $1.00
            if na > 0 and na < 100:
                raw_sum = round(ya + na, 2)
                fees_c = round(_kalshi_taker_fee_cents(ya) + _kalshi_taker_fee_cents(na), 2)
                net_cost = round(raw_sum + fees_c, 2)
                if raw_sum < 100.0:
                    bundles.append({
                        "group": g,
                        "series": st,
                        "ticker": tk,
                        "title": title,
                        "yes_ask_cents": ya,
                        "no_ask_cents": na,
                        "raw_sum_cents": raw_sum,
                        "est_taker_fees_cents": fees_c,
                        "net_cost_cents": net_cost,
                        "net_edge_cents": round(100.0 - net_cost, 2),
                        "guaranteed_profit": net_cost < 100.0,
                        "volume": round(vol, 2),
                        "open_interest": round(oi, 2),
                        "volume_tier": vol_meta["volume_tier"],
                        "execution_note": vol_meta["execution_note"],
                    })

            # 2) Wide-spread maker / limit-order capture candidate
            if spread is not None and spread >= min_maker_spread_cents and vol >= min_maker_volume and yb > 0:
                mid = round((yb + ya) / 2.0, 1)
                makers.append({
                    "group": g,
                    "series": st,
                    "ticker": tk,
                    "title": title,
                    "yes_bid_cents": yb,
                    "yes_ask_cents": ya,
                    "spread_cents": spread,
                    "suggested_bid_cents": round(yb + 1.0, 1) if spread >= 4.0 else mid,
                    "suggested_ask_cents": round(ya - 1.0, 1) if spread >= 4.0 else mid,
                    "midpoint_cents": mid,
                    "volume": round(vol, 2),
                    "open_interest": round(oi, 2),
                    "volume_tier": vol_meta["volume_tier"],
                    "execution_note": vol_meta["execution_note"],
                })

            # 3) High-liquidity flow radar (tight <=2c, vol >= 1,000)
            if vol >= 1000.0 and spread is not None and spread <= 2.0:
                high_liq_flow.append({
                    "group": g,
                    "series": st,
                    "ticker": tk,
                    "title": title,
                    "yes_bid_cents": yb,
                    "yes_ask_cents": ya,
                    "spread_cents": spread,
                    "volume": round(vol, 2),
                    "open_interest": round(oi, 2),
                    "close_time": m.get("close_time"),
                    "classification": SINGLE_VENUE_EDGE if g == "crypto" else "HIGH_LIQ_SPORTS",
                    "volume_tier": vol_meta["volume_tier"],
                })

    bundles.sort(key=lambda x: x["net_edge_cents"], reverse=True)
    makers.sort(key=lambda x: (x["spread_cents"], x["volume"]), reverse=True)
    high_liq_flow.sort(key=lambda x: x["volume"], reverse=True)

    payload = {
        "cached": False,
        "group": group,
        "scanned_markets": scanned_total,
        "bundle_arbs_count": len(bundles),
        "wide_makers_count": len(makers),
        "high_liq_flow_count": len(high_liq_flow),
        "bundle_arbs": bundles[:25],
        "wide_makers": makers[:30],
        "high_liq_flow": high_liq_flow[:25],
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _BUNDLE_CACHE[cache_key] = (time.monotonic(), payload)
    return payload


@router.get("/sports/slate/{sport}")
async def sports_slate(
    sport: Literal["nba", "nhl", "nfl", "cbb", "cfb"],
    date: Optional[str] = Query(None, description="YYYY-MM-DD (defaults to today UTC)"),
) -> dict[str, Any]:
    """
    Free zero-key daily game slate for NBA, NHL (api-web.nhle.com), NFL, CBB, and CFB (ESPN).
    Useful for pairing Kalshi game tickers with exact tipoff/puck-drop times and records.
    """
    date_iso = (date or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
    cache_key = f"{sport}|{date_iso}"
    now_ts = time.monotonic()
    hit = _SLATE_CACHE.get(cache_key)
    if hit and (now_ts - hit[0]) < 180.0:
        out = dict(hit[1])
        out["cached"] = True
        out["cache_age_seconds"] = round(now_ts - hit[0], 1)
        return out

    games: list[dict[str, Any]] = []
    source = ""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        if sport == "nhl":
            source = "api-web.nhle.com"
            resp = await client.get(f"{NHL_API_BASE}/schedule/{date_iso}")
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"NHL API returned HTTP {resp.status_code}")
            for day in (resp.json().get("gameWeek") or []):
                if day.get("date") != date_iso:
                    continue
                for g in (day.get("games") or []):
                    away = g.get("awayTeam") or {}
                    home = g.get("homeTeam") or {}
                    games.append({
                        "game_id": g.get("id"),
                        "matchup": f"{away.get('abbrev', '?')} @ {home.get('abbrev', '?')}",
                        "away_team": away.get("abbrev"),
                        "home_team": home.get("abbrev"),
                        "start_utc": g.get("startTimeUTC"),
                        "venue": (g.get("venue") or {}).get("default"),
                        "game_state": g.get("gameState"),
                    })
        else:
            source = "site.api.espn.com"
            espn_date = date_iso.replace("-", "")
            path = ESPN_PATHS[sport]
            resp = await client.get(f"{ESPN_BASE}/{path}/scoreboard", params={"dates": espn_date})
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"ESPN scoreboard returned HTTP {resp.status_code}")
            for ev in (resp.json().get("events") or []):
                comps = ev.get("competitions") or []
                comp = comps[0] if comps else {}
                competitors = comp.get("competitors") or []
                home = next((c for c in competitors if c.get("homeAway") == "home"), {})
                away = next((c for c in competitors if c.get("homeAway") == "away"), {})
                games.append({
                    "game_id": ev.get("id"),
                    "matchup": ev.get("shortName") or ev.get("name"),
                    "away_team": (away.get("team") or {}).get("abbreviation"),
                    "away_record": ((away.get("records") or [{}])[0]).get("summary"),
                    "home_team": (home.get("team") or {}).get("abbreviation"),
                    "home_record": ((home.get("records") or [{}])[0]).get("summary"),
                    "start_utc": ev.get("date"),
                    "status": ((ev.get("status") or {}).get("type") or {}).get("shortDetail"),
                })

    payload = {
        "cached": False,
        "sport": sport,
        "date": date_iso,
        "source": source,
        "count": len(games),
        "games": games,
        "timestamp": int(time.time()),
    }
    _SLATE_CACHE[cache_key] = (time.monotonic(), payload)
    return payload


@router.get("/crypto/radar")
async def crypto_radar(
    max_distance_pct: float = Query(6.0, ge=0.5, le=25.0),
) -> dict[str, Any]:
    """
    Live Crypto edge radar combining CoinGecko spot (BTC/ETH/SOL) with Kalshi
    short-term markets (KXBTC15M, KXBTCD, KXETHD). Flags SINGLE_VENUE_EDGE
    (never misclassified as cross-venue arb) with exact spot cushion & volume tier.
    """
    now_ts = time.monotonic()
    hit = _CRYPTO_CACHE.get(f"radar|{max_distance_pct}")
    if hit and (now_ts - hit[0]) < 45.0:
        out = dict(hit[1])
        out["cached"] = True
        out["cache_age_seconds"] = round(now_ts - hit[0], 1)
        return out

    errors: dict[str, str] = {}
    spots: dict[str, float] = {}
    contracts: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        cg_task = client.get(
            COINGECKO_URL,
            params={"ids": "bitcoin,ethereum,solana", "vs_currencies": "usd"},
        )
        series_list = [("BTC", "KXBTC15M"), ("BTC", "KXBTCD"), ("ETH", "KXETHD")]
        k_tasks = [
            client.get(f"{KALSHI_BASE}/markets", params={"series_ticker": st, "status": "open", "limit": 80})
            for _, st in series_list
        ]
        res = await asyncio.gather(cg_task, *k_tasks, return_exceptions=True)

    cg_resp = res[0]
    if isinstance(cg_resp, Exception) or cg_resp.status_code != 200:
        errors["coingecko"] = str(cg_resp) if isinstance(cg_resp, Exception) else f"HTTP {cg_resp.status_code}"
    else:
        j = cg_resp.json()
        spots = {
            "BTC": float((j.get("bitcoin") or {}).get("usd") or 0),
            "ETH": float((j.get("ethereum") or {}).get("usd") or 0),
            "SOL": float((j.get("solana") or {}).get("usd") or 0),
        }

    for (sym, st), resp in zip(series_list, res[1:]):
        if isinstance(resp, Exception):
            errors[st] = str(resp)
            continue
        if resp.status_code != 200:
            errors[st] = f"HTTP {resp.status_code}"
            continue
        spot = spots.get(sym, 0.0)
        for m in (resp.json().get("markets") or []):
            tk = str(m.get("ticker") or "")
            yb = _extract_cents(m, "yes", "bid")
            ya = _extract_cents(m, "yes", "ask")
            if ya <= 0 or ya >= 100:
                continue
            vol = _extract_qty(m, "volume")
            oi = _extract_qty(m, "open_interest")
            spread = round(ya - yb, 2) if (ya >= yb and yb >= 0) else None
            strike = m.get("floor_strike")
            dist_usd = None
            dist_pct = None
            if strike is not None and spot > 0:
                dist_usd = round(spot - float(strike), 2)
                dist_pct = round((dist_usd / spot) * 100.0, 2)
                if st != "KXBTC15M" and abs(dist_pct) > max_distance_pct:
                    continue
            if st != "KXBTC15M" and vol < 100:
                continue
            vol_meta = classify_volume_tier(max(vol, oi), spread)
            contracts.append({
                "symbol": sym,
                "series": st,
                "ticker": tk,
                "title": str(m.get("yes_sub_title") or m.get("title") or tk)[:70],
                "spot_usd": spot,
                "floor_strike": strike,
                "cushion_usd": dist_usd,
                "cushion_pct": dist_pct,
                "yes_bid_cents": yb,
                "yes_ask_cents": ya,
                "spread_cents": spread,
                "volume": round(vol, 2),
                "open_interest": round(oi, 2),
                "close_time": m.get("close_time"),
                "classification": SINGLE_VENUE_EDGE,
                "guaranteed_profit": False,
                "volume_tier": vol_meta["volume_tier"],
                "execution_note": vol_meta["execution_note"],
            })

    contracts.sort(key=lambda x: x["volume"], reverse=True)
    payload = {
        "cached": False,
        "spot_prices_usd": spots,
        "count": len(contracts),
        "contracts": contracts[:30],
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _CRYPTO_CACHE[f"radar|{max_distance_pct}"] = (time.monotonic(), payload)
    return payload
