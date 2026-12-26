from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Body, Query

from kalshi_pro_stream import KalshiProStreamState

router = APIRouter(tags=["kalshi-pro"])

_STREAM_STATE = KalshiProStreamState(lookback_sec=300)
_STREAM_META: dict[str, Any] = {
    "messages_ingested": 0,
    "last_ingest_ts": None,
}


def get_stream_state() -> KalshiProStreamState:
    return _STREAM_STATE


@router.post("/mm/pro/ingest")
async def mm_pro_ingest(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Ingest a single Kalshi v2 WebSocket envelope (or {"messages": [...]}) into the ring buffer."""
    now = time.time()
    msgs = payload.get("messages")
    batch = msgs if isinstance(msgs, list) else [payload]
    updated: list[str] = []
    for msg in batch:
        if not isinstance(msg, dict):
            continue
        tk = _STREAM_STATE.ingest_message(msg, now_ts=now)
        if tk:
            updated.append(tk)
            _STREAM_META["messages_ingested"] += 1
            _STREAM_META["last_ingest_ts"] = round(now, 2)
    return {
        "ok": True,
        "ingested": len(updated),
        "updated_tickers": sorted(set(updated)),
        "messages_total": _STREAM_META["messages_ingested"],
    }


@router.get("/mm/pro/screener")
async def mm_pro_screener(
    only_allowed: bool = Query(False, description="Filter to markets passing mm_guards"),
    sports: str | None = Query(None, description="Comma-separated sport filter, e.g. nba,nfl,nhl"),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Return Kalshi Pro-style screener rows (sub-cent spread, 5m taker flow, skew, gate status)."""
    now = time.time()
    seen = set(_STREAM_STATE.tickers) | set(_STREAM_STATE.trades) | set(_STREAM_STATE.yes_books) | set(_STREAM_STATE.no_books)
    sport_filter = _parse_sports_filter(sports)
    rows = []
    for tk in seen:
        sp = _series_to_sport(tk)
        if sport_filter and sp not in sport_filter:
            continue
        snap = _STREAM_STATE.snapshot(tk, now_ts=now)
        snap["sport"] = sp
        if only_allowed and not snap["allowed_for_mm"]:
            continue
        rows.append(snap)
    rows.sort(
        key=lambda r: (
            1 if r["allowed_for_mm"] else 0,
            -SPORT_PRIORITY.get(r.get("sport") or "", 99),
            r["taker_5m_usd"],
            r["yes_size_usd"] + r["no_size_usd"],
        ),
        reverse=True,
    )
    return {
        "lookback_sec": _STREAM_STATE.lookback_sec,
        "tracked_tickers": len(seen),
        "returned": min(len(rows), limit),
        "messages_ingested": _STREAM_META["messages_ingested"],
        "last_ingest_ts": _STREAM_META["last_ingest_ts"],
        "rows": rows[:limit],
    }


@router.get("/mm/pro/scalp-preview")
async def mm_pro_scalp_preview(
    edge_cents: float = Query(4.0, ge=0.5, le=20.0, description="Hypothetical fair-value edge above mid in cents"),
    only_allowed: bool = Query(True, description="Only evaluate tickers passing mm_guards"),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    """Read-only preview feeding live Kalshi Pro screener spreads into plan_strict_scalp."""
    from edgeforce_ports import ScalpPlanRequest, plan_strict_scalp

    now = time.time()
    seen = set(_STREAM_STATE.tickers) | set(_STREAM_STATE.trades) | set(_STREAM_STATE.yes_books) | set(_STREAM_STATE.no_books)
    age_ms = 0.0
    if _STREAM_META.get("last_ingest_ts") is not None:
        age_ms = max(0.0, (now - float(_STREAM_META["last_ingest_ts"])) * 1000.0)

    rows: list[dict[str, Any]] = []
    for tk in seen:
        snap = _STREAM_STATE.snapshot(tk, now_ts=now)
        if only_allowed and not snap.get("allowed_for_mm"):
            continue
        bid = snap.get("yes_bid_dollars")
        ask = snap.get("yes_ask_dollars")
        mid_c = snap.get("mid_cents")
        if bid is None or ask is None or mid_c is None:
            continue
        fair_p = round(min(0.99, max(0.01, (float(mid_c) + float(edge_cents)) / 100.0)), 4)
        ser = tk.split("-", 1)[0] if "-" in tk else tk
        plan = plan_strict_scalp(
            ScalpPlanRequest(
                venue="kalshi",
                market_id=tk,
                series=ser,
                fair_probability=fair_p,
                best_bid=float(bid),
                best_ask=float(ask),
                buy_limit=float(bid),
                market_data_age_ms=round(age_ms, 1),
            )
        )
        rows.append({
            "ticker": tk,
            "series": ser,
            "mid_cents": mid_c,
            "spread_cents": snap.get("spread_cents"),
            "minutes_to_expiry": snap.get("minutes_to_expiry"),
            "allowed_for_mm": snap.get("allowed_for_mm"),
            "fair_probability": fair_p,
            "scalp_status": plan.get("status"),
            "entry_limit": plan.get("entry_limit"),
            "exit_limit": plan.get("exit_limit"),
            "buy_fee_per_contract": plan.get("buy_fee_per_contract"),
            "sell_fee_per_contract": plan.get("sell_fee_per_contract"),
            "expected_net_per_contract": plan.get("expected_net_per_contract"),
            "reasons": plan.get("reasons", []),
        })

    rows.sort(
        key=lambda r: (r["scalp_status"] == "paper_approved", r.get("expected_net_per_contract") or -999.0),
        reverse=True,
    )
    return {
        "ok": True,
        "execution_mode": "paper_only",
        "edge_cents_assumed": edge_cents,
        "data_age_ms": round(age_ms, 1),
        "returned": min(len(rows), limit),
        "rows": rows[:limit],
    }



def _series_to_sport(ticker: str) -> str | None:
    t = ticker.upper()
    if t.startswith("KXNBAGAME"):
        return "nba"
    if t.startswith("KXNFLGAME"):
        return "nfl"
    if t.startswith("KXNHLGAME"):
        return "nhl"
    if t.startswith(("KXNCAAMBGAME", "KXNCAAWBGAME")):
        return "ncaab"
    if t.startswith("KXNCAAFGAME"):
        return "ncaaf"
    if t.startswith("KXMLBGAME"):
        return "mlb"
    if t.startswith(("KXEPLGAME", "KXUCLGAME", "KXLALIGAGAME", "KXSERIEAGAME", "KXBUNDESLIGAGAME", "KXLIGUE1GAME", "KXMLSGAME")):
        return "soccer"
    return None


SPORT_PRIORITY: dict[str, int] = {
    "nba": 0,
    "nfl": 1,
    "nhl": 2,
    "soccer": 3,
    "ncaaf": 4,
    "ncaab": 5,
    "mlb": 6,
}


def _parse_sports_filter(sports: Any) -> set[str] | None:
    if not isinstance(sports, str) or not sports.strip():
        return None
    allowed = {s.strip().lower() for s in sports.split(",") if s.strip()}
    return allowed or None



_ODDS_API_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_ODDS_API_BUDGET: dict[str, Any] = {"day": "", "used": 0, "soccer_used": 0, "remaining": None}


def _odds_api_sport_key(ticker: str, sport: str) -> str | None:
    t = ticker.upper()
    if t.startswith("KXEPLGAME"):
        return "soccer_epl"
    if t.startswith("KXLALIGAGAME"):
        return "soccer_spain_la_liga"
    if t.startswith("KXSERIEAGAME"):
        return "soccer_italy_serie_a"
    if t.startswith("KXBUNDESLIGAGAME"):
        return "soccer_germany_bundesliga"
    if t.startswith("KXLIGUE1GAME"):
        return "soccer_france_ligue_one"
    if t.startswith("KXMLSGAME"):
        return "soccer_usa_mls"
    return {
        "nba": "basketball_nba",
        "nhl": "icehockey_nhl",
        "nfl": "americanfootball_nfl",
        "ncaab": "basketball_ncaab",
        "ncaaf": "americanfootball_ncaaf",
    }.get(sport)


async def _fetch_odds_api_fallback(client: httpx.AsyncClient, sport_key: str) -> list[dict[str, Any]]:
    import os
    from datetime import datetime, timezone

    api_key = os.getenv("ODDS_API_KEY", "").strip()
    if not api_key or not sport_key:
        return []
    ttl = float(os.getenv("ODDS_API_CACHE_TTL_SEC", "21600"))
    daily_cap = int(os.getenv("ODDS_API_DAILY_BUDGET", "12"))
    now = time.time()
    cached = _ODDS_API_CACHE.get(sport_key)
    if cached and (now - cached[0]) < ttl:
        return cached[1]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    soccer_cap = int(os.getenv("ODDS_API_SOCCER_DAILY_BUDGET", "2"))
    is_soccer = sport_key.startswith("soccer_")
    if _ODDS_API_BUDGET["day"] != today:
        _ODDS_API_BUDGET["day"] = today
        _ODDS_API_BUDGET["used"] = 0
        _ODDS_API_BUDGET["soccer_used"] = 0
    if _ODDS_API_BUDGET["used"] >= daily_cap:
        return cached[1] if cached else []
    if is_soccer and _ODDS_API_BUDGET["soccer_used"] >= soccer_cap:
        return cached[1] if cached else []
    try:
        r = await client.get(
            f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds",
            params={"apiKey": api_key, "regions": "us", "markets": "h2h", "oddsFormat": "decimal"},
            timeout=6.0,
        )
        rem = r.headers.get("x-requests-remaining")
        if rem is not None:
            _ODDS_API_BUDGET["remaining"] = int(float(rem))
        _ODDS_API_BUDGET["used"] += 1
        if is_soccer:
            _ODDS_API_BUDGET["soccer_used"] += 1
        if r.status_code != 200:
            return cached[1] if cached else []
        rows: list[dict[str, Any]] = []
        for ev in r.json():
            home, away = ev.get("home_team"), ev.get("away_team")
            if not home or not away:
                continue
            for bm in ev.get("bookmakers", []):
                bkey = bm.get("key") or "unknown"
                for mkt in bm.get("markets", []):
                    if mkt.get("key") != "h2h":
                        continue
                    for out in mkt.get("outcomes", []):
                        price = float(out.get("price") or 0)
                        if price > 1.0:
                            rows.append({
                                "sportsbook": bkey,
                                "market_type": "moneyline",
                                "home_team": home,
                                "away_team": away,
                                "selection": out.get("name"),
                                "odds_probability": round(1.0 / price, 5),
                            })
        _ODDS_API_CACHE[sport_key] = (now, rows)
        return rows
    except Exception:
        return cached[1] if cached else []


def _sharp_sport_for_ticker(ticker: str, sport: str) -> str:
    """Map ticker/sport to a verified /sharp/odds sport slug."""
    t = ticker.upper()
    if t.startswith("KXEPLGAME"):
        return "epl"
    if sport == "ncaab":
        return "cbb"
    if sport == "ncaaf":
        return "cfb"
    return sport


@router.get("/mm/pro/research-preview")
async def mm_pro_research_preview(
    sharp_weight: float = Query(0.70, ge=0.0, le=1.0, description="Blend weight on devigged sharp consensus"),
    trials: int = Query(5000, ge=500, le=20000, description="Monte Carlo simulation trials"),
    only_allowed: bool = Query(True, description="Only evaluate tickers passing mm_guards"),
    sports: str | None = Query(None, description="Comma-separated sport filter, e.g. nba,nfl,nhl"),
    limit: int = Query(40, ge=1, le=100),
) -> dict[str, Any]:
    """Read-only, paper-only Monte Carlo + exact sharp-book devig + team injury + outdoor weather."""
    import os
    import httpx
    from fair_value_research import (
        InjuryContext,
        WeatherInput,
        run_matchup_monte_carlo,
        sharp_consensus_from_odds,
    )
    from team_lookup import NFL_STADIUMS, count_team_kill_switches, parse_kalshi_game_ticker

    now = time.time()
    seen = set(_STREAM_STATE.tickers) | set(_STREAM_STATE.trades) | set(_STREAM_STATE.yes_books) | set(_STREAM_STATE.no_books)
    port = os.getenv("PORT", "8000")
    local_base = f"http://127.0.0.1:{port}"

    injury_cache: dict[str, list[dict[str, Any]]] = {}
    sharp_cache: dict[str, list[dict[str, Any]]] = {}
    weather_cache: dict[str, WeatherInput] = {}
    rows: list[dict[str, Any]] = []

    sport_filter = _parse_sports_filter(sports)
    ordered_tickers = sorted(
        seen,
        key=lambda tk: (SPORT_PRIORITY.get(_series_to_sport(tk) or "", 99), tk),
    )

    async with httpx.AsyncClient(timeout=4.5) as client:
        for tk in ordered_tickers:
            snap = _STREAM_STATE.snapshot(tk, now_ts=now)
            if only_allowed and not snap.get("allowed_for_mm"):
                continue
            mid_c = snap.get("mid_cents")
            bid = snap.get("yes_bid_dollars")
            ask = snap.get("yes_ask_dollars")
            if mid_c is None or bid is None or ask is None:
                continue

            sport = _series_to_sport(tk) or "nba"
            if sport_filter and sport not in sport_filter:
                continue
            espn_sport = "cbb" if sport == "ncaab" else ("cfb" if sport == "ncaaf" else sport)
            sharp_sport = _sharp_sport_for_ticker(tk, sport)
            parsed = parse_kalshi_game_ticker(tk, sport)

            if espn_sport not in injury_cache:
                try:
                    ir = await client.get(f"{local_base}/espn/injuries/{espn_sport}")
                    injury_cache[espn_sport] = ir.json().get("kill_switches", []) if ir.status_code == 200 else []
                except Exception:
                    injury_cache[espn_sport] = []

            if sharp_sport not in sharp_cache:
                try:
                    sr = await client.get(f"{local_base}/sharp/odds", params={"sport": sharp_sport, "market": "moneyline", "limit": 100})
                    sharp_cache[sharp_sport] = sr.json().get("odds", []) if sr.status_code == 200 else []
                except Exception:
                    sharp_cache[sharp_sport] = []

            # Exact devigged sharp consensus when matchup resolves
            matched_sharp = None
            matched_via = "sharp_books"
            if parsed["home_name"] and parsed["away_name"] and parsed["target_name"]:
                matched_sharp = sharp_consensus_from_odds(
                    sharp_cache[sharp_sport],
                    home_team=parsed["home_name"],
                    away_team=parsed["away_name"],
                    target_team=parsed["target_name"],
                )
                if matched_sharp is None:
                    oa_key = _odds_api_sport_key(tk, sport)
                    if oa_key:
                        oa_rows = await _fetch_odds_api_fallback(client, oa_key)
                        matched_sharp = sharp_consensus_from_odds(
                            oa_rows,
                            home_team=parsed["home_name"],
                            away_team=parsed["away_name"],
                            target_team=parsed["target_name"],
                        )
                        if matched_sharp is not None:
                            matched_via = "odds_api"

            base_p = max(0.01, min(0.99, float(mid_c) / 100.0))
            if matched_sharp is not None:
                sharp_p = float(matched_sharp["sharp_prob"])
                fair_source = f"{matched_via}({matched_sharp['books_used']})"
            else:
                sharp_p = base_p
                fair_source = "kalshi_mid_fallback"

            # Team-specific ESPN injury counts
            team_ks = count_team_kill_switches(injury_cache[espn_sport], parsed["target_name"])
            opp_name = parsed["away_name"] if parsed["target_name"] == parsed["home_name"] else parsed["home_name"]
            opp_ks = count_team_kill_switches(injury_cache[espn_sport], opp_name)

            # Free Open-Meteo weather for outdoor NFL stadiums
            wx_input = None
            if sport == "nfl" and parsed["home_code"] in NFL_STADIUMS:
                hc = parsed["home_code"]
                if hc not in weather_cache:
                    lat, lon, is_dome = NFL_STADIUMS[hc]
                    if is_dome:
                        weather_cache[hc] = WeatherInput(is_dome=True)
                    else:
                        try:
                            wr = await client.get(
                                "https://api.open-meteo.com/v1/forecast",
                                params={
                                    "latitude": lat,
                                    "longitude": lon,
                                    "current": "temperature_2m,precipitation,wind_speed_10m",
                                    "temperature_unit": "fahrenheit",
                                    "wind_speed_unit": "mph",
                                },
                            )
                            cur = wr.json().get("current", {}) if wr.status_code == 200 else {}
                            weather_cache[hc] = WeatherInput(
                                temp_f=float(cur.get("temperature_2m", 65.0)),
                                precip_mm=float(cur.get("precipitation", 0.0)),
                                wind_mph=float(cur.get("wind_speed_10m", 0.0)),
                                is_dome=False,
                            )
                        except Exception:
                            weather_cache[hc] = WeatherInput()
                wx_input = weather_cache[hc]

            mc = run_matchup_monte_carlo(
                sport=sport,
                sharp_prob=sharp_p,
                injury=InjuryContext(team_kill_switches=team_ks, opp_kill_switches=opp_ks),
                weather=wx_input,
                sharp_weight=sharp_weight,
                trials=trials,
                seed=42,
            )
            edge_c = round((mc["blended_fair_prob"] - base_p) * 100.0, 2)
            rows.append({
                "ticker": tk,
                "sport": sport,
                "matchup": f"{parsed['away_code']}@{parsed['home_code']}" if parsed["away_code"] and parsed["home_code"] else None,
                "mid_cents": mid_c,
                "spread_cents": snap.get("spread_cents"),
                "fair_source": fair_source,
                "sharp_prob": mc["sharp_prob"],
                "mc_prob": mc["mc_prob"],
                "mc_se": mc["mc_se"],
                "blended_fair_prob": mc["blended_fair_prob"],
                "edge_vs_mid_cents": edge_c,
                "team_injury_ks": team_ks,
                "opp_injury_ks": opp_ks,
                "weather_note": mc["weather"]["note"],
                "paper_only": True,
            })

    rows.sort(
        key=lambda r: (
            r["fair_source"] != "kalshi_mid_fallback",
            abs(r["edge_vs_mid_cents"]),
            -SPORT_PRIORITY.get(r["sport"], 99),
        ),
        reverse=True,
    )
    sport_counts: dict[str, int] = {}
    for r in rows[:limit]:
        sp = r["sport"]
        sport_counts[sp] = sport_counts.get(sp, 0) + 1
    return {
        "ok": True,
        "execution_mode": "paper_only",
        "sharp_weight": sharp_weight,
        "trials": trials,
        "returned": min(len(rows), limit),
        "sport_counts": sport_counts,
        "odds_api_daily_cap": int(os.getenv("ODDS_API_DAILY_BUDGET", "12")),
        "odds_api_soccer_daily_cap": int(os.getenv("ODDS_API_SOCCER_DAILY_BUDGET", "2")),
        "odds_api_used_today": _ODDS_API_BUDGET["used"],
        "odds_api_soccer_used_today": _ODDS_API_BUDGET["soccer_used"],
        "odds_api_remaining": _ODDS_API_BUDGET["remaining"],
        "rows": rows[:limit],
    }
