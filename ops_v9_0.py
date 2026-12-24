"""
FlatLine Pro v9.0 — Ops, Security Status, Live Ticker Watch & Backup ESPN Grader
Zero-key endpoints for:
  - GET /ops/status        (execution mode, rebate countdown, CORS restriction state)
  - GET /ops/watch         (live Kalshi v2 top-of-book watch for comma-separated tickers)
  - GET /ops/grader/score  (backup ESPN scoreboard final scores for manual/automated grading)
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["flatline-v9-0-ops"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ESPN_SCOREBOARD = {
    "nba": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
    "nhl": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
    "nfl": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
    "cbb": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
    "cfb": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
}
HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.11"}
PM_REBATE_END = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _best_cents(raw: Any) -> float | None:
    best = None
    for item in (raw or []):
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        px = float(item[0])
        qty = float(item[1])
        if qty <= 0:
            continue
        c = round(px * 100.0, 2) if px <= 1.0 else round(px, 2)
        if best is None or c > best:
            best = c
    return best


FLATLINE_VERSION = "v9.30"

_OPS_CLIENT: httpx.AsyncClient | None = None
_OPS_LIMITS = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=30.0)


def _get_ops_client() -> httpx.AsyncClient:
    global _OPS_CLIENT
    if _OPS_CLIENT is None or _OPS_CLIENT.is_closed:
        _OPS_CLIENT = httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, limits=_OPS_LIMITS)
    return _OPS_CLIENT


@router.get("/ops/status")
async def ops_status() -> dict[str, Any]:
    """Runtime security & execution posture snapshot (never exposes secret values)."""
    from proxy_upgrades import get_pm_us_rebate_status
    allowed = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
    now = datetime.now(timezone.utc)
    days_left = max(0.0, (PM_REBATE_END - now).total_seconds() / 86400.0)
    rebate_active, rebate_note = get_pm_us_rebate_status(now)
    mm_path = os.getenv("MM_STATE_PATH", "/tmp/flatline_mm_state.json").strip() or "/tmp/flatline_mm_state.json"
    mm_blob_configured = bool(os.getenv("MM_STATE_BLOB_URL", "").strip())
    mm_backend = "azure_blob" if mm_blob_configured else ("tmp" if mm_path.startswith("/tmp/") else "file")
    try:
        pm_maker_mult = max(0.0, min(0.1, float(os.getenv("PM_US_MAKER_FEE_MULT", "0.0").strip())))
    except ValueError:
        pm_maker_mult = 0.0
    return {
        "version": FLATLINE_VERSION,
        "execution_mode": os.getenv("EXECUTION_MODE", "paper"),
        "kalshi_use_demo": os.getenv("KALSHI_USE_DEMO", "true").lower() == "true",
        "cors_restricted": bool(allowed),
        "allowed_origins_count": len(allowed),
        "sharp_api_configured": bool(os.getenv("SHARP_API_KEY", "").strip()),
        "odds_api_configured": bool(os.getenv("ODDS_API_KEY", "").strip()),
        "pm_us_rebate_active": rebate_active,
        "pm_us_rebate_days_left": round(days_left, 2),
        "pm_us_rebate_note": rebate_note,
        "pm_us_maker_fee_mult": pm_maker_mult,
        "mm_state_backend": mm_backend,
        "mm_state_ephemeral_tmp": (not mm_blob_configured) and mm_path.startswith("/tmp/"),
        "timestamp": int(time.time()),
    }


async def _watch_one(client: httpx.AsyncClient, ticker: str) -> dict[str, Any]:
    tk = ticker.strip().upper()
    try:
        r_m, r_ob = await asyncio.gather(
            client.get(f"{KALSHI_BASE}/markets/{tk}"),
            client.get(f"{KALSHI_BASE}/markets/{tk}/orderbook", params={"depth": 3}),
        )
        m = (r_m.json() or {}).get("market") or {} if r_m.status_code == 200 else {}
        ob = ((r_ob.json() or {}).get("orderbook_fp") or (r_ob.json() or {}).get("orderbook") or {}) if r_ob.status_code == 200 else {}
        yb = _best_cents(ob.get("yes_dollars") or ob.get("yes"))
        nb = _best_cents(ob.get("no_dollars") or ob.get("no"))
        ya = round(100.0 - nb, 2) if nb is not None else None
        sp = round(ya - yb, 2) if (ya is not None and yb is not None) else None
        return {
            "ok": r_m.status_code == 200 or r_ob.status_code == 200,
            "ticker": tk,
            "title": m.get("title") or tk,
            "status": m.get("status"),
            "yes_bid_cents": yb,
            "yes_ask_cents": ya,
            "spread_cents": sp,
            "volume": m.get("volume"),
            "result": m.get("result") or None,
        }
    except Exception as exc:
        return {"ok": False, "ticker": tk, "error": str(exc)[:80]}


@router.get("/ops/watch")
async def ops_watch(
    tickers: str = Query(..., description="Comma-separated Kalshi tickers (max 12)"),
) -> dict[str, Any]:
    """Batch live price/status check for pending paper positions."""
    items = [t.strip() for t in tickers.split(",") if t.strip()][:12]
    if not items:
        raise HTTPException(status_code=400, detail="Provide at least one ticker")
    client = _get_ops_client()
    rows = await asyncio.gather(*[_watch_one(client, t) for t in items])
    return {"count": len(rows), "positions": list(rows), "timestamp": int(time.time())}


@router.get("/ops/grader/score")
async def ops_grader_score(
    sport: str = Query("nba", pattern="^(nba|nhl|nfl|cbb|cfb)$"),
    date: str | None = Query(None, description="YYYYMMDD or YYYY-MM-DD"),
) -> dict[str, Any]:
    """Backup zero-key ESPN scoreboard final-score puller for paper-card grading."""
    url = ESPN_SCOREBOARD[sport.lower()]
    params: dict[str, str] = {}
    if date:
        params["dates"] = date.replace("-", "")
    resp = await _get_ops_client().get(url, params=params)
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"ESPN HTTP {resp.status_code}")

    events = (resp.json() or {}).get("events") or []
    games: list[dict[str, Any]] = []
    for ev in events:
        comps = ev.get("competitions") or []
        if not comps:
            continue
        comp = comps[0]
        competitors = comp.get("competitors") or []
        home = next((c for c in competitors if c.get("homeAway") == "home"), {})
        away = next((c for c in competitors if c.get("homeAway") == "away"), {})
        status = (comp.get("status") or {}).get("type") or {}
        h_abbr = (home.get("team") or {}).get("abbreviation") or ""
        a_abbr = (away.get("team") or {}).get("abbreviation") or ""
        h_sc = home.get("score")
        a_sc = away.get("score")
        winner = None
        if status.get("completed") and h_sc is not None and a_sc is not None:
            try:
                winner = h_abbr if int(h_sc) > int(a_sc) else (a_abbr if int(a_sc) > int(h_sc) else "TIE")
            except ValueError:
                winner = None
        games.append({
            "matchup": f"{a_abbr} @ {h_abbr}",
            "away": a_abbr,
            "home": h_abbr,
            "away_score": a_sc,
            "home_score": h_sc,
            "completed": bool(status.get("completed")),
            "status": status.get("shortDetail") or status.get("description") or "",
            "winner": winner,
        })

    return {
        "sport": sport.lower(),
        "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "count": len(games),
        "games": games,
        "source": "espn_public_scoreboard",
        "timestamp": int(time.time()),
    }
