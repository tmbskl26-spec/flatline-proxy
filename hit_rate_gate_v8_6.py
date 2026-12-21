"""
FlatLine Pro v8.6 — Automated L5/L10 Hit-Rate & Goalie Gate (NHL + NBA)
Zero-key public feeds only:
  - NHL: search.d3.nhle.com + api-web.nhle.com (game logs + roster goalies)
  - NBA: site.web.api.espn.com (athlete search + gamelog incl. PRA/PR/PA/RA/3PT)
Strictly read-only research gating; zero API keys, zero parlays/combos.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["flatline-v8-6-hit-rate-gate"])

NHL_SEARCH_URL = "https://search.d3.nhle.com/api/v1/search/player"
NHL_API_BASE = "https://api-web.nhle.com/v1"
ESPN_SEARCH_URL = "https://site.web.api.espn.com/apis/common/v3/search"
ESPN_NBA_GAMELOG = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{athlete_id}/gamelog"

HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.6"}

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
CACHE_TTL_SEC = 180.0

NHL_STAT_MAP: dict[str, str] = {
    "points": "points", "pts": "points", "p": "points",
    "goals": "goals", "g": "goals",
    "assists": "assists", "ast": "assists", "a": "assists",
    "shots": "shots", "sog": "shots", "s": "shots",
    "powerplaypoints": "powerPlayPoints", "ppp": "powerPlayPoints",
    "plusminus": "plusMinus",
    "pim": "pim",
}

NBA_SINGLE_MAP: dict[str, str] = {
    "pts": "points", "points": "points", "p": "points",
    "reb": "totalRebounds", "rebounds": "totalRebounds", "r": "totalRebounds",
    "ast": "assists", "assists": "assists", "a": "assists",
    "3pt": "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
    "3pm": "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
    "threes": "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
    "blk": "blocks", "blocks": "blocks",
    "stl": "steals", "steals": "steals",
    "to": "turnovers", "tov": "turnovers", "turnovers": "turnovers",
    "min": "minutes", "minutes": "minutes",
}

NBA_COMBO_MAP: dict[str, list[str]] = {
    "pra": ["points", "totalRebounds", "assists"],
    "pr": ["points", "totalRebounds"],
    "pa": ["points", "assists"],
    "ra": ["totalRebounds", "assists"],
    "stocks": ["blocks", "steals"],
    "bs": ["blocks", "steals"],
}


def _cache_get(key: str) -> Optional[dict[str, Any]]:
    hit = _CACHE.get(key)
    if not hit:
        return None
    ts, payload = hit
    if (time.monotonic() - ts) >= CACHE_TTL_SEC:
        return None
    out = dict(payload)
    out["cached"] = True
    out["cache_age_seconds"] = round(time.monotonic() - ts, 1)
    return out


def _cache_set(key: str, payload: dict[str, Any]) -> dict[str, Any]:
    _CACHE[key] = (time.monotonic(), payload)
    return payload


def _parse_stat_val(raw: Any) -> float:
    """Parse numeric or 'made-attempted' strings (e.g., '4-10' -> 4.0)."""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s or s in ("-", "--", "N/A"):
        return 0.0
    if "-" in s and not s.startswith("-"):
        head = s.split("-", 1)[0].strip()
        try:
            return float(head)
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _compute_hit_stats(values: list[float], line: float, side: Literal["over", "under"]) -> dict[str, Any]:
    """Compute L5, L10, and Season hit rates, averages, min/max, streak & gate verdict."""
    def _hit(v: float) -> bool:
        return (v > line) if side == "over" else (v < line)

    def _window(arr: list[float]) -> dict[str, Any]:
        if not arr:
            return {"games": 0, "hits": 0, "hit_rate_pct": 0.0, "avg": 0.0, "min": 0.0, "max": 0.0}
        hits = sum(1 for v in arr if _hit(v))
        return {
            "games": len(arr),
            "hits": hits,
            "hit_rate_pct": round((hits / len(arr)) * 100.0, 1),
            "avg": round(sum(arr) / len(arr), 2),
            "min": round(min(arr), 2),
            "max": round(max(arr), 2),
        }

    l5 = _window(values[:5])
    l10 = _window(values[:10])
    season = _window(values)

    streak = 0
    for v in values:
        if _hit(v):
            streak += 1
        else:
            break

    if len(values) < 5:
        verdict = "LOW_SAMPLE"
        note = f"Only {len(values)} games logged — verify manually before sizing."
    elif l10["hit_rate_pct"] >= 70.0 and l5["hit_rate_pct"] >= 60.0:
        verdict = "PASS_STRONG"
        note = f"Strong {side.upper()} hit rate: L5 {l5['hit_rate_pct']}% · L10 {l10['hit_rate_pct']}%."
    elif l10["hit_rate_pct"] >= 60.0:
        verdict = "LEAN"
        note = f"Moderate {side.upper()} edge: L10 {l10['hit_rate_pct']}% (L5 {l5['hit_rate_pct']}%)."
    elif l10["hit_rate_pct"] <= 30.0:
        verdict = "PASS_FADE"
        note = f"Weak {side.upper()} hit rate: L10 {l10['hit_rate_pct']}% — consider opposite side or skip."
    else:
        verdict = "NEUTRAL"
        note = f"Coin-flip profile: L5 {l5['hit_rate_pct']}% · L10 {l10['hit_rate_pct']}%."

    return {
        "side": side,
        "line": line,
        "l5": l5,
        "l10": l10,
        "season": season,
        "current_hit_streak": streak,
        "verdict": verdict,
        "gate_note": note,
    }


@router.get("/gate/nhl/player")
async def gate_nhl_player(
    name: str = Query(..., min_length=2, description="NHL player name (e.g., Connor McDavid)"),
    stat: str = Query("points", description="points, goals, assists, shots, ppp"),
    line: float = Query(0.5, description="Prop line (e.g., 0.5 or 2.5)"),
    side: Literal["over", "under"] = Query("over"),
) -> dict[str, Any]:
    """Automated NHL L5/L10/Season hit-rate gate from api-web.nhle.com."""
    stat_key = NHL_STAT_MAP.get(stat.strip().lower().replace("_", "").replace(" ", ""))
    if not stat_key:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported NHL stat '{stat}'. Use one of: points, goals, assists, shots, ppp, plusMinus, pim.",
        )

    ck = f"nhl_player|{name.strip().lower()}|{stat_key}|{line}|{side}"
    cached = _cache_get(ck)
    if cached:
        return cached

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        sr = await client.get(NHL_SEARCH_URL, params={"culture": "en-us", "limit": 8, "q": name.strip()})
        if sr.status_code != 200:
            raise HTTPException(status_code=502, detail=f"NHL search returned HTTP {sr.status_code}")
        hits = sr.json() or []
        if not hits:
            raise HTTPException(status_code=404, detail=f"No NHL player found for '{name}'.")

        q_low = name.strip().lower()
        hits.sort(
            key=lambda p: (
                bool(p.get("active")),
                str(p.get("name") or "").lower() == q_low,
                q_low in str(p.get("name") or "").lower(),
            ),
            reverse=True,
        )
        player = hits[0]
        pid = player.get("playerId")

        gl_resp = await client.get(f"{NHL_API_BASE}/player/{pid}/game-log/now")
        if gl_resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"NHL gamelog returned HTTP {gl_resp.status_code}")
        game_log = gl_resp.json().get("gameLog") or []

    values: list[float] = []
    recent: list[dict[str, Any]] = []
    for g in game_log:
        val = _parse_stat_val(g.get(stat_key))
        values.append(val)
        if len(recent) < 10:
            recent.append({
                "date": g.get("gameDate"),
                "opponent": g.get("opponentAbbrev"),
                "home_road": g.get("homeRoadFlag"),
                "value": val,
                "toi": g.get("toi"),
                "hit": (val > line) if side == "over" else (val < line),
            })

    stats = _compute_hit_stats(values, line, side)
    payload = {
        "cached": False,
        "sport": "nhl",
        "source": "api-web.nhle.com",
        "player": {
            "id": str(pid),
            "name": player.get("name"),
            "team": player.get("teamAbbrev") or player.get("lastTeamAbbrev"),
            "position": player.get("positionCode"),
            "active": bool(player.get("active")),
        },
        "stat": stat_key,
        **stats,
        "recent_games": recent,
        "timestamp": int(time.time()),
    }
    return _cache_set(ck, payload)


@router.get("/gate/nhl/goalies")
async def gate_nhl_goalies(
    team: str = Query(..., min_length=2, max_length=4, description="NHL 3-letter team abbrev (e.g., CAR, EDM, VGK)"),
) -> dict[str, Any]:
    """NHL team goalie roster + L5 form + most-recent-start / fatigue gate."""
    tm = team.strip().upper()
    ck = f"nhl_goalies|{tm}"
    cached = _cache_get(ck)
    if cached:
        return cached

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        rr = await client.get(f"{NHL_API_BASE}/roster/{tm}/current")
        if rr.status_code != 200:
            raise HTTPException(status_code=502, detail=f"NHL roster for {tm} returned HTTP {rr.status_code}")
        raw_goalies = (rr.json().get("goalies") or [])[:4]

        async def _load_goalie(g: dict[str, Any]) -> dict[str, Any]:
            gid = g.get("id")
            full_name = f"{(g.get('firstName') or {}).get('default', '')} {(g.get('lastName') or {}).get('default', '')}".strip()
            try:
                gr = await client.get(f"{NHL_API_BASE}/player/{gid}/game-log/now")
                gl = (gr.json().get("gameLog") or []) if gr.status_code == 200 else []
            except Exception:
                gl = []
            l5 = gl[:5]
            shots_against = [int(x.get("shotsAgainst") or 0) for x in l5]
            ga = [int(x.get("goalsAgainst") or 0) for x in l5]
            saves = [
                int(x.get("saves")) if x.get("saves") is not None else max(0, sa - g_a)
                for x, sa, g_a in zip(l5, shots_against, ga)
            ]
            sv_pcts = [float(x.get("savePctg") or 0.0) for x in l5 if x.get("savePctg") is not None]
            wins = sum(1 for x in l5 if str(x.get("decision") or "").upper() == "W")
            tot_sa = sum(shots_against)
            avg_sv = round(sum(saves) / len(saves), 1) if saves else 0.0
            agg_sv_pct = round(sum(saves) / tot_sa, 3) if tot_sa > 0 else (round(sum(sv_pcts) / len(sv_pcts), 3) if sv_pcts else 0.0)
            avg_gaa = round(sum(ga) / len(ga), 2) if ga else 0.0
            return {
                "id": str(gid),
                "name": full_name,
                "sweater_number": g.get("sweaterNumber"),
                "games_logged": len(gl),
                "last_start_date": gl[0].get("gameDate") if gl else None,
                "last_opponent": gl[0].get("opponentAbbrev") if gl else None,
                "last_decision": gl[0].get("decision") if gl else None,
                "l5_record_wins": wins,
                "l5_games": len(l5),
                "l5_avg_saves": avg_sv,
                "l5_sv_pct": agg_sv_pct,
                "l5_avg_ga": avg_gaa,
            }

        goalies = list(await asyncio.gather(*[_load_goalie(g) for g in raw_goalies]))

    goalies.sort(
        key=lambda x: (x.get("last_start_date") or "", x.get("games_logged") or 0),
        reverse=True,
    )
    likely = goalies[0]["name"] if goalies and goalies[0].get("last_start_date") else None
    payload = {
        "cached": False,
        "sport": "nhl",
        "team": tm,
        "source": "api-web.nhle.com",
        "likely_starter_by_recency": likely,
        "confirm_note": "Verify day-of starter on DailyFaceoff / team morning skate before locking goalie or game legs.",
        "goalies": goalies,
        "timestamp": int(time.time()),
    }
    return _cache_set(ck, payload)


@router.get("/gate/nba/player")
async def gate_nba_player(
    name: str = Query(..., min_length=2, description="NBA player name (e.g., Jayson Tatum)"),
    stat: str = Query("pts", description="pts, reb, ast, 3pt, blk, stl, to, min, pra, pr, pa, ra, stocks"),
    line: float = Query(19.5, description="Prop line (e.g., 24.5 or 6.5)"),
    side: Literal["over", "under"] = Query("over"),
) -> dict[str, Any]:
    """Automated NBA L5/L10/Season hit-rate + minutes-trend gate from ESPN public APIs."""
    key_norm = stat.strip().lower().replace("_", "").replace(" ", "").replace("+", "")
    is_combo = key_norm in NBA_COMBO_MAP
    if not is_combo and key_norm not in NBA_SINGLE_MAP:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported NBA stat '{stat}'. Use: pts, reb, ast, 3pt, blk, stl, to, min, pra, pr, pa, ra, stocks.",
        )

    ck = f"nba_player|{name.strip().lower()}|{key_norm}|{line}|{side}"
    cached = _cache_get(ck)
    if cached:
        return cached

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        sr = await client.get(
            ESPN_SEARCH_URL,
            params={
                "query": name.strip(),
                "limit": 5,
                "type": "player",
                "sport": "basketball",
                "league": "nba",
            },
        )
        if sr.status_code != 200:
            raise HTTPException(status_code=502, detail=f"ESPN NBA search returned HTTP {sr.status_code}")
        items = (sr.json().get("items") or [])
        if not items:
            raise HTTPException(status_code=404, detail=f"No NBA player found for '{name}'.")

        q_low = name.strip().lower()
        items.sort(
            key=lambda p: (
                str(p.get("displayName") or "").lower() == q_low,
                q_low in str(p.get("displayName") or "").lower(),
            ),
            reverse=True,
        )
        player = items[0]
        aid = player.get("id")

        gl_resp = await client.get(ESPN_NBA_GAMELOG.format(athlete_id=aid))
        if gl_resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"ESPN NBA gamelog returned HTTP {gl_resp.status_code}")
        gl_json = gl_resp.json()

    col_names: list[str] = gl_json.get("names") or []
    idx_map = {n: i for i, n in enumerate(col_names)}
    events_meta: dict[str, Any] = gl_json.get("events") or {}

    all_events: list[dict[str, Any]] = []
    for stype in (gl_json.get("seasonTypes") or []):
        for cat in (stype.get("categories") or []):
            for ev in (cat.get("events") or []):
                all_events.append(ev)

    # Sort newest first using events metadata gameDate when present
    all_events.sort(
        key=lambda ev: str((events_meta.get(str(ev.get("eventId") or "")) or {}).get("gameDate") or ""),
        reverse=True,
    )

    min_idx = idx_map.get("minutes")
    target_cols = NBA_COMBO_MAP[key_norm] if is_combo else [NBA_SINGLE_MAP[key_norm]]
    target_idxs = [idx_map[c] for c in target_cols if c in idx_map]
    if not target_idxs:
        raise HTTPException(status_code=502, detail=f"Stat columns {target_cols} missing in ESPN gamelog response.")

    values: list[float] = []
    minutes_list: list[float] = []
    recent: list[dict[str, Any]] = []
    for ev in all_events:
        arr = ev.get("stats") or []
        val = round(sum(_parse_stat_val(arr[i]) for i in target_idxs if i < len(arr)), 2)
        mins = _parse_stat_val(arr[min_idx]) if (min_idx is not None and min_idx < len(arr)) else 0.0
        values.append(val)
        if mins > 0:
            minutes_list.append(mins)
        if len(recent) < 10:
            meta = events_meta.get(str(ev.get("eventId") or "")) or {}
            opp_info = meta.get("opponent") or {}
            recent.append({
                "event_id": ev.get("eventId"),
                "date": str(meta.get("gameDate") or "")[:10] or None,
                "opponent": opp_info.get("abbreviation"),
                "at_vs": meta.get("atVs"),
                "minutes": mins,
                "value": val,
                "hit": (val > line) if side == "over" else (val < line),
            })

    stats = _compute_hit_stats(values, line, side)
    l3_min = round(sum(minutes_list[:3]) / len(minutes_list[:3]), 1) if minutes_list[:3] else 0.0
    season_min = round(sum(minutes_list) / len(minutes_list), 1) if minutes_list else 0.0
    minutes_flag = "OK"
    if season_min >= 18.0 and l3_min > 0 and l3_min < (season_min * 0.75):
        minutes_flag = "MINUTES_DROP_ALERT"

    payload = {
        "cached": False,
        "sport": "nba",
        "source": "site.web.api.espn.com",
        "player": {
            "id": str(aid),
            "name": player.get("displayName"),
            "short_name": player.get("shortName"),
        },
        "stat": key_norm.upper(),
        "minutes_trend": {
            "l3_avg_min": l3_min,
            "season_avg_min": season_min,
            "flag": minutes_flag,
        },
        **stats,
        "recent_games": recent,
        "timestamp": int(time.time()),
    }
    return _cache_set(ck, payload)
