#!/usr/bin/env python3
"""FlatLine Hourly Auto-Grader v5 (all 5 autonomous paper discovery engines + grading + alerts).

Upgrades over auto_grader_v4.py:
  1. Arbs -> `Arb_Snapshots` (tagged `PAPER-AUTO`):
       net_roi_pct >= MIN_NET_ROI_PCT (0.5), max_fillable_stake_usd >= MIN_DEPTH_USD (25.0),
       zero injury KILL_SWITCH, zero parlays/KXMVECROSSCATEGORY.
  2. Low-Hold Hedges / Near-Arbs -> `Arb_Snapshots` (tagged `PAPER-AUTO [HEDGE/LOW-HOLD]`):
       HEDGE_MIN_ROI_PCT (-1.5) <= net_roi_pct < MIN_NET_ROI_PCT, deduped by
       polymarket_slug|kalshi_ticker|utc_date, capped at max 5 rows/run.
  3. Live Game Dips -> `SalePoints_GameDips` (tagged `PAPER-AUTO [DIP]`):
       tracks baseline market prices in `.flatline_grader_state.json`, flags live/in-progress
       games with drops >= DIP_MIN_CENTS (8c), excludes active injury KILL_SWITCH teams,
       posts `type: "game_dip_salepoint"` matching Code_v2.gs (A1:P1).
  4. +EV Edges -> `SalePoints_GameDips` (tagged `PAPER-AUTO [EDGE]`):
       uses sharp cross-venue consensus / optional POST /edge/fairvalue to flag edges
       >= EDGE_MIN_PTS (2.0c); gracefully skips without errors if ODDS_API_KEY is unset.
  5. Crypto 9-coin snapshots & >=2% moves -> `SalePoints_Crypto` (tagged `PAPER-AUTO`).

All v4 grading, schema alignment, alert, and guardrail features preserved:
  - Bet Ledger (Row 5, B5:R5, blank Col A) ESPN final-score grading (skips player props).
  - SalePoints_Crypto (A1:Q1), SalePoints_GameDips (A1:P1), Arb_Snapshots (A1:R1).
  - Filtered ALERT_WEBHOOK_URL Discord/Slack/generic JSON alerts (never logs URL).
  - EXECUTION_MODE=paper, Polymarket US (gateway.polymarket.us) + Kalshi v2 only,
    zero parlays/combos, zero hardcoded secrets, safe dry-run mode.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

DEFAULT_PROXY_BASE_URL = (
    "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io"
)
DEFAULT_GSHEET_ID = "1ucTNnGoLF1Hq9AjUv3NVwdviM7EbXjZiqccblLRBrwQ"
DEFAULT_STATE_FILE = ".flatline_grader_state.json"
TARGET_TABS = (
    "Bet Ledger",
    "SalePoints_Crypto",
    "SalePoints_GameDips",
    "Arb_Snapshots",
)
SPORTS = ("nba", "nfl", "cbb", "cfb", "nhl", "soccer")
INJURY_SPORTS = ("nba", "nfl", "nhl")
POLYMARKET_US_HOST = "gateway.polymarket.us"
USER_AGENT = "FlatLine-AutoGrader/6.1 (paper-mode; GitHub-Actions)"

OPEN_STATUSES = {"open", "pending", "live", "ungraded", "active", ""}
PARLAY_PATTERN = re.compile(
    r"(kxmvecrosscategory|\bparlay\b|\bcombo\b|\bsgp\b|multi[- ]?leg|same[- ]?game\s+parlay)",
    re.I,
)
PLAYER_PROP_KEYWORD_RE = re.compile(
    r"\b(player\s*prop|prop|anytime\s*td|touchdown|points|assists|rebounds|shots(?:\s+on\s+goal)?|"
    r"sog|yards|yds|rushing|passing|receiving|strikeouts|hits|saves|goals|threes|3pt|blocks|steals|"
    r"pra|pts|reb|ast|1\+\s*point|first\s+basket|double[- ]double)\b",
    re.I,
)
SPREAD_LINE_RE = re.compile(r"([+-]\d+(?:\.\d+)?)\s*$")
TOTAL_LINE_RE = re.compile(r"^(?:over|under|o|u)\s*(\d+(?:\.\d+)?)\b", re.I)

FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("date", "timestamp"),
    "sport": ("sport",),
    "league": ("league",),
    "market_type": ("market_type", "type"),
    "status": ("status",),
    "result": ("result",),
    "graded_at": ("graded_at",),
    "settled_price": ("settled_price",),
    "current_price": ("spot_price", "current_price"),
    "target_exit": ("target_exit", "target_price", "sale_point", "target"),
    "stop_loss": ("stop_loss", "stop_price", "stop"),
    "symbol": ("symbol", "asset", "coin"),
    "venue": ("venue", "exchange"),
    "ticker_slug": ("ticker_slug", "ticker", "market_ticker", "slug", "market_id"),
    "pm_slug": ("polymarket_us_slug", "pm_slug", "polymarket_slug"),
    "kalshi_ticker": ("kalshi_ticker",),
    "game_match": ("game_match", "game", "matchup", "event_matchup", "event"),
    "event_matchup": ("event_matchup", "event_title", "game_match"),
    "selection": ("selection", "pick", "side"),
    "notes": ("notes", "source_notes"),
    "score_clock": ("score_clock",),
    "closing_price": ("closing_odds_price", "closing_price"),
    "payout": ("payout", "payout_usd"),
    "net_pnl": ("net_p_l", "net_p_l_usd", "net_pnl", "net_pnl_usd", "pnl"),
    "roi": ("roi", "roi_pct", "net_roi"),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def normalize_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9@\s]+", " ", str(value or "").lower())).strip()


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    cleaned = re.sub(r"[$,%\s,¢]", "", str(value))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_iso_date(value: Any) -> date | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(value or ""))
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def parse_iso_datetime(value: Any) -> datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def col_idx_to_a1(index_1based: int) -> str:
    letters = []
    n = index_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def detect_header_row(all_values: list[list[Any]], tab_name: str) -> tuple[int, list[str]]:
    if not all_values:
        return 0, []
    tab_signals: dict[str, set[str]] = {
        "Bet Ledger": {"date", "event_matchup", "selection", "status"},
        "SalePoints_Crypto": {"timestamp", "symbol", "target_exit", "stop_loss"},
        "SalePoints_GameDips": {"timestamp", "game_match", "dip_price"},
        "Arb_Snapshots": {"timestamp", "polymarket_us_slug", "kalshi_ticker"},
    }
    wanted = tab_signals.get(tab_name, {"timestamp", "date", "status"})
    best_idx = 0
    best_score = -1
    for idx, row in enumerate(all_values[:15]):
        norm = [normalize_header(c) for c in row]
        score = sum(1 for tok in wanted if tok in norm)
        if score > best_score:
            best_score = score
            best_idx = idx
            if score >= 3:
                break
    return best_idx, [normalize_header(c) for c in all_values[best_idx]]


def resolve_col(col_map: dict[str, int], field_key: str) -> int | None:
    for alias in FIELD_ALIASES.get(field_key, (field_key,)):
        if alias in col_map:
            return col_map[alias]
    return None


def get_field(row_map: dict[str, Any], field_key: str) -> Any:
    for alias in FIELD_ALIASES.get(field_key, (field_key,)):
        if alias in row_map and str(row_map[alias]).strip() != "":
            return row_map[alias]
    return ""


def is_parlay_row(row_map: dict[str, Any]) -> bool:
    for key in (
        "market_type",
        "selection",
        "event_matchup",
        "ticker_slug",
        "kalshi_ticker",
        "pm_slug",
        "notes",
    ):
        val = str(get_field(row_map, key) or row_map.get(key, ""))
        if val and PARLAY_PATTERN.search(val):
            return True
    return False


def is_player_prop_row(row_map: dict[str, Any]) -> bool:
    market_type = str(get_field(row_map, "market_type")).strip().lower()
    if "prop" in market_type:
        return True
    selection = str(get_field(row_map, "selection")).strip()
    if selection and PLAYER_PROP_KEYWORD_RE.search(selection):
        return True
    return False


def enforce_guardrails() -> dict[str, str]:
    execution_mode = os.getenv("EXECUTION_MODE", "paper").strip().lower()
    if execution_mode != "paper":
        raise SystemExit(
            f"Refusing to run: EXECUTION_MODE must be 'paper' (got '{execution_mode}')."
        )
    polymarket_host = os.getenv("POLYMARKET_US_HOST", POLYMARKET_US_HOST).strip().lower()
    if polymarket_host != POLYMARKET_US_HOST:
        raise SystemExit(
            f"Refusing to run: POLYMARKET_US_HOST must be '{POLYMARKET_US_HOST}'."
        )
    allow_live = env_bool("ALLOW_LIVE_ORDERS", default=False)
    if allow_live:
        raise SystemExit(
            "Refusing to run: ALLOW_LIVE_ORDERS must be 'false' (strictly paper-only)."
        )
    return {
        "execution_mode": execution_mode,
        "allow_live_orders": "false",
        "polymarket_us_host": polymarket_host,
        "allow_parlays": "false",
    }


def load_state(state_path: Path) -> dict[str, Any]:
    default = {
        "logged_arb_keys": [],
        "logged_dip_keys": [],
        "logged_edge_keys": [],
        "market_baselines": {},
        "crypto_last_log_at": "",
        "crypto_last_prices": {},
        "trend_history": {},
        "prop_trend_history": {},
        "daily_paper_pnl_usd": 0.0,
    }
    if not state_path.exists():
        return default
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "logged_arb_keys": list(data.get("logged_arb_keys") or [])[-500:],
                "logged_dip_keys": list(data.get("logged_dip_keys") or [])[-500:],
                "logged_edge_keys": list(data.get("logged_edge_keys") or [])[-500:],
                "market_baselines": dict(data.get("market_baselines") or {}),
                "crypto_last_log_at": str(data.get("crypto_last_log_at") or ""),
                "crypto_last_prices": dict(data.get("crypto_last_prices") or {}),
                "trend_history": dict(data.get("trend_history") or {}),
        "prop_trend_history": dict(data.get("prop_trend_history") or {}),
                "daily_paper_pnl_usd": float(safe_float(data.get("daily_paper_pnl_usd")) or 0.0),
            }
    except Exception:
        pass
    return default


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    baselines = dict(state.get("market_baselines") or {})
    if len(baselines) > 500:
        baselines = dict(list(baselines.items())[-500:])
    payload = {
        "logged_arb_keys": list(state.get("logged_arb_keys") or [])[-500:],
        "logged_dip_keys": list(state.get("logged_dip_keys") or [])[-500:],
        "logged_edge_keys": list(state.get("logged_edge_keys") or [])[-500:],
        "market_baselines": baselines,
        "crypto_last_log_at": str(state.get("crypto_last_log_at") or ""),
        "crypto_last_prices": dict(state.get("crypto_last_prices") or {}),
        "trend_history": dict(list(dict(state.get("trend_history") or {}).items())[-500:]),
        "prop_trend_history": dict(list(dict(state.get("prop_trend_history") or {}).items())[-500:]),
        "daily_paper_pnl_usd": round(float(safe_float(state.get("daily_paper_pnl_usd")) or 0.0), 4),
    }
    state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def fetch_json(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    retries: int = 2,
) -> tuple[int, Any, str | None]:
    last_err: str | None = None
    for attempt in range(retries + 1):
        try:
            resp = client.get(url) if method == "GET" else client.post(url, json=json_body or {})
            ctype = resp.headers.get("content-type", "")
            payload: Any = None
            if "json" in ctype.lower():
                try:
                    payload = resp.json()
                except Exception:
                    payload = resp.text[:500]
            else:
                payload = resp.text[:500]
            return resp.status_code, payload, None
        except httpx.HTTPError as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    return 0, None, last_err


def poll_proxy(base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    results: dict[str, Any] = {
        "base_url": base,
        "polled_at": utc_now_iso(),
        "health": None,
        "ops_status": None,
        "crypto_spot": None,
        "espn": {},
        "injuries": {},
        "kalshi_markets": None,
        "polymarket_markets": None,
        "arbs": None,
        "edge_fairvalue": None,
        "alerts_check": None,
        "errors": [],
    }

    with httpx.Client(
        timeout=25.0,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    ) as client:
        st, data, err = fetch_json(client, "GET", f"{base}/health", retries=3)
        results["health"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/health status={st} err={err}")

        st, data, err = fetch_json(client, "GET", f"{base}/ops/status", retries=2)
        results["ops_status"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/ops/status status={st} err={err}")

        st, data, err = fetch_json(client, "GET", f"{base}/crypto/spot")
        results["crypto_spot"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/crypto/spot status={st} err={err}")

        for sport in SPORTS:
            st, data, err = fetch_json(client, "GET", f"{base}/espn/{sport}")
            results["espn"][sport] = {"status": st, "data": data, "error": err}
            if err:
                results["errors"].append(f"/espn/{sport} err={err}")

        for sport in INJURY_SPORTS:
            st, data, err = fetch_json(client, "GET", f"{base}/espn/injuries/{sport}", retries=1)
            results["injuries"][sport] = {"status": st, "data": data, "error": err}

        st, data, err = fetch_json(client, "GET", f"{base}/kalshi/markets")
        results["kalshi_markets"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/kalshi/markets status={st} err={err}")

        st, data, err = fetch_json(client, "GET", f"{base}/polymarket/markets")
        results["polymarket_markets"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/polymarket/markets status={st} err={err}")

        st, data, err = fetch_json(client, "GET", f"{base}/arbs")
        results["arbs"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/arbs status={st} err={err}")

        # Optional /edge/fairvalue check (gracefully skipped when no sharp quotes returned)
        st, data, err = fetch_json(
            client,
            "POST",
            f"{base}/edge/fairvalue",
            json_body={"odds_api_sport": "basketball_nba", "method": "power"},
            retries=0,
        )
        fv_note = (
            "ok"
            if st == 200
            else (
                "skipped_no_sharp_quotes"
                if st == 400 and isinstance(data, dict) and "No sharp quotes" in str(data.get("detail") or "")
                else f"http_{st}"
            )
        )
        results["edge_fairvalue"] = {"status": st, "data": data, "error": err, "note": fv_note}

        st, data, err = fetch_json(
            client,
            "POST",
            f"{base}/alerts/check",
            json_body={"source": "github_actions_hourly_v6_1", "execution_mode": "paper"},
            retries=1,
        )
        results["alerts_check"] = {"status": st, "data": data, "error": err}

    return results


def extract_crypto_prices(snapshot: dict[str, Any]) -> dict[str, float]:
    prices: dict[str, float] = {}
    data = (snapshot.get("crypto_spot") or {}).get("data")
    if isinstance(data, dict):
        container = (
            data.get("prices_usd")
            if isinstance(data.get("prices_usd"), dict)
            else (data.get("prices") if isinstance(data.get("prices"), dict) else data)
        )
        if isinstance(container, dict):
            for k, v in container.items():
                sym = str(k).upper().replace("-USD", "").replace("USDT", "").strip()
                if isinstance(v, (int, float)):
                    prices[sym] = float(v)
                elif isinstance(v, dict):
                    for pk in ("price", "spot", "usd", "last", "mid"):
                        fv = safe_float(v.get(pk))
                        if fv is not None:
                            prices[sym] = fv
                            break
    return prices


def extract_market_lookup(payload: Any) -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    items: list[Any] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("markets", "data", "results", "events"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
    for item in items:
        if not isinstance(item, dict):
            continue
        for id_key in ("ticker", "market_ticker", "slug", "id"):
            raw_id = item.get(id_key)
            if raw_id:
                lookup[str(raw_id).strip().lower()] = item
    return lookup


def extract_espn_games(espn_map: dict[str, Any]) -> list[dict[str, Any]]:
    games: list[dict[str, Any]] = []
    for sport, info in espn_map.items():
        data = (info or {}).get("data")
        events = []
        if isinstance(data, dict):
            if isinstance(data.get("events"), list):
                events = data["events"]
            elif isinstance(data.get("games"), list):
                events = data["games"]
        elif isinstance(data, list):
            events = data
        for ev in events:
            if isinstance(ev, dict):
                ev_copy = dict(ev)
                ev_copy.setdefault("_sport", sport)
                games.append(ev_copy)
    return games


def parse_espn_competitors(ev: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    comps = ev.get("competitions") or []
    if not comps or not isinstance(comps, list):
        return None
    competitors = (comps[0] or {}).get("competitors") or []
    if len(competitors) != 2:
        return None
    parsed = []
    for c in competitors:
        score = safe_float(c.get("score"))
        if score is None:
            return None
        team = c.get("team") or {}
        aliases = set()
        for key in ("displayName", "shortDisplayName", "name", "location", "abbreviation"):
            val = normalize_text(team.get(key))
            if val:
                aliases.add(val)
        parsed.append(
            {
                "homeAway": str(c.get("homeAway") or "").lower(),
                "score": score,
                "abbr": str(team.get("abbreviation") or "").upper(),
                "display_name": str(team.get("displayName") or ""),
                "aliases": aliases,
            }
        )
    return parsed[0], parsed[1]


def is_espn_game_final(ev: dict[str, Any]) -> bool:
    status_obj = ev.get("status") or {}
    type_obj = status_obj.get("type") or {}
    state = str(ev.get("state") or type_obj.get("state") or "").strip().lower()
    completed = type_obj.get("completed") is True
    return completed or state in {"post", "final", "completed"}


def is_espn_game_live(ev: dict[str, Any]) -> bool:
    status_obj = ev.get("status") or {}
    type_obj = status_obj.get("type") or {}
    state = str(ev.get("state") or type_obj.get("state") or "").strip().lower()
    return state == "in"


def espn_score_clock(ev: dict[str, Any]) -> str:
    status_obj = ev.get("status") or {}
    type_obj = status_obj.get("type") or {}
    detail = str(type_obj.get("shortDetail") or type_obj.get("detail") or "").strip()
    parsed = parse_espn_competitors(ev)
    if parsed:
        t1, t2 = parsed
        return f"{t1['abbr']} {int(t1['score'])}-{int(t2['score'])} {t2['abbr']} ({detail})".strip()
    return detail


def _alias_matches(phrase: str, aliases: set[str]) -> bool:
    p = normalize_text(phrase)
    if not p:
        return False
    p_padded = f" {p} "
    for a in aliases:
        if not a:
            continue
        if len(a) <= 4:
            if f" {a} " in p_padded:
                return True
        elif a in p or p in a:
            return True
    return False


def match_espn_final_game(
    event_matchup: str,
    row_date_str: str,
    espn_games: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    matchup_norm = normalize_text(event_matchup)
    if not matchup_norm:
        return None
    row_d = parse_iso_date(row_date_str)
    candidates: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for ev in espn_games:
        if not is_espn_game_final(ev):
            continue
        ev_d = parse_iso_date(ev.get("date"))
        if row_d is not None and ev_d is not None and abs((ev_d - row_d).days) > 1:
            continue
        parsed = parse_espn_competitors(ev)
        if not parsed:
            continue
        t1, t2 = parsed
        short_norm = normalize_text(ev.get("shortName"))
        name_norm = normalize_text(ev.get("name"))
        exact_match = matchup_norm == short_norm or matchup_norm == name_norm
        both_teams = _alias_matches(matchup_norm, t1["aliases"]) and _alias_matches(
            matchup_norm, t2["aliases"]
        )
        if exact_match or both_teams:
            candidates.append((ev, t1, t2))
    if len(candidates) != 1:
        return None
    return candidates[0]


def grade_espn_selection(
    selection: str,
    market_type: str,
    t1: dict[str, Any],
    t2: dict[str, Any],
) -> tuple[str | None, str | None]:
    sel = selection.strip()
    if not sel:
        return None, "empty_selection"
    sel_clean = re.sub(r"\s*\([^)]*\)\s*$", "", sel).strip()
    mt = market_type.strip().lower()

    m_tot = TOTAL_LINE_RE.match(sel_clean)
    if m_tot:
        direction = sel_clean[0].lower()
        line = float(m_tot.group(1))
        total_pts = t1["score"] + t2["score"]
        if total_pts == line:
            return "Push", f"total={total_pts} line={line}"
        if direction == "o":
            return ("Win" if total_pts > line else "Loss"), f"over total={total_pts} vs {line}"
        return ("Win" if total_pts < line else "Loss"), f"under total={total_pts} vs {line}"

    m_spr = SPREAD_LINE_RE.search(sel_clean)
    if m_spr:
        spread_val = float(m_spr.group(1))
        team_part = sel_clean[: m_spr.start()].strip()
        m1 = _alias_matches(team_part, t1["aliases"])
        m2 = _alias_matches(team_part, t2["aliases"])
        if m1 == m2:
            return None, "ambiguous_spread_team"
        picked, opp = (t1, t2) if m1 else (t2, t1)
        adj = picked["score"] + spread_val
        if adj == opp["score"]:
            return "Push", f"spread {picked['abbr']} {picked['score']}{spread_val:+} == {opp['score']}"
        return (
            "Win" if adj > opp["score"] else "Loss",
            f"spread {picked['abbr']} {picked['score']}{spread_val:+} vs {opp['score']}",
        )

    team_part = re.sub(r"\b(moneyline|ml)\b", "", sel_clean, flags=re.I).strip()
    if team_part and ("moneyline" in sel_clean.lower() or "ml" in sel_clean.lower() or "straight" in mt or "ml" in mt):
        m1 = _alias_matches(team_part, t1["aliases"])
        m2 = _alias_matches(team_part, t2["aliases"])
        if m1 == m2:
            return None, "ambiguous_ml_team"
        picked, opp = (t1, t2) if m1 else (t2, t1)
        if picked["score"] == opp["score"]:
            return "Push", f"ml tie {picked['score']}-{opp['score']}"
        return (
            "Win" if picked["score"] > opp["score"] else "Loss",
            f"ml {picked['abbr']} {picked['score']}-{opp['score']}",
        )
    return None, "unsupported_selection_format"


def evaluate_crypto_row(
    row_map: dict[str, Any], crypto_prices: dict[str, float]
) -> dict[str, Any]:
    sym = str(get_field(row_map, "symbol")).upper().replace("-USD", "").replace("USDT", "").strip()
    spot = crypto_prices.get(sym)
    if spot is None:
        return {}
    target = safe_float(get_field(row_map, "target_exit"))
    stop = safe_float(get_field(row_map, "stop_loss"))
    updates: dict[str, Any] = {"current_price": round(spot, 6)}
    if target is not None and spot >= target:
        updates["status"] = "Hit Target"
        updates["result"] = "WIN"
        updates["settled_price"] = round(spot, 6)
        updates["graded_at"] = utc_now_iso()
    elif stop is not None and spot <= stop:
        updates["status"] = "Stopped Out"
        updates["result"] = "LOSS"
        updates["settled_price"] = round(spot, 6)
        updates["graded_at"] = utc_now_iso()
    return updates


def evaluate_gamedip_row(
    row_map: dict[str, Any], espn_games: list[dict[str, Any]]
) -> dict[str, Any]:
    query = str(get_field(row_map, "game_match")).strip().lower()
    if not query:
        return {}
    for ev in espn_games:
        name = str(ev.get("name") or ev.get("shortName") or ev.get("title") or "").lower()
        if name and (query in name or name in query) and is_espn_game_final(ev):
            return {"status": "Final", "graded_at": utc_now_iso()}
    return {}


def evaluate_arb_snapshot_row(
    row_map: dict[str, Any],
    kalshi_lookup: dict[str, dict[str, Any]],
    poly_lookup: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    pm_slug = str(get_field(row_map, "pm_slug")).strip().lower()
    k_ticker = str(get_field(row_map, "kalshi_ticker")).strip().lower()
    if not pm_slug and not k_ticker:
        return {}
    pm_mkt = poly_lookup.get(pm_slug) if pm_slug else None
    k_mkt = kalshi_lookup.get(k_ticker) if k_ticker else None
    settled_states = {"settled", "finalized", "resolved", "closed"}
    pm_done = str((pm_mkt or {}).get("status") or (pm_mkt or {}).get("state") or "").lower() in settled_states
    k_done = str((k_mkt or {}).get("status") or (k_mkt or {}).get("state") or "").lower() in settled_states
    if pm_done or k_done:
        outcomes = []
        if pm_done:
            outcomes.append(f"PM:{str((pm_mkt or {}).get('result') or (pm_mkt or {}).get('outcome') or 'CLOSED').upper()}")
        if k_done:
            outcomes.append(f"K:{str((k_mkt or {}).get('result') or (k_mkt or {}).get('outcome') or 'CLOSED').upper()}")
        return {
            "status": "Settled" if (pm_done and k_done) else "Partial",
            "result": " / ".join(outcomes),
            "graded_at": utc_now_iso(),
        }
    return {}


def evaluate_bet_ledger_row(
    row_map: dict[str, Any],
    kalshi_lookup: dict[str, dict[str, Any]],
    poly_lookup: dict[str, dict[str, Any]],
    espn_games: list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    venue = str(get_field(row_map, "venue")).strip().lower()
    event_txt = str(get_field(row_map, "event_matchup")).strip()
    selection_txt = str(get_field(row_map, "selection")).strip()
    market_type = str(get_field(row_map, "market_type")).strip()
    date_txt = str(get_field(row_map, "date")).strip()
    if not event_txt and not selection_txt:
        return {}, "empty"

    tokens = re.findall(r"[A-Za-z0-9\-_]{8,}", f"{event_txt} {selection_txt}")
    for tok in tokens:
        low = tok.lower()
        mkt = (
            kalshi_lookup.get(low)
            if "kalshi" in venue
            else (poly_lookup.get(low) if "poly" in venue else (kalshi_lookup.get(low) or poly_lookup.get(low)))
        )
        if mkt:
            raw_status = str(mkt.get("status") or mkt.get("state") or "").strip().lower()
            outcome = str(mkt.get("result") or mkt.get("outcome") or mkt.get("winner") or "").strip().lower()
            if raw_status in {"settled", "finalized", "resolved"} and outcome in {"yes", "no", "push"}:
                sel_low = selection_txt.lower()
                if outcome == "push":
                    mapped = "Push"
                elif f" {outcome}" in f" {sel_low}" or sel_low == outcome:
                    mapped = "Win"
                else:
                    mapped = "Loss"
                return (
                    {"status": mapped, "result": outcome.upper(), "graded_at": utc_now_iso()},
                    "market_settled",
                )

    if is_player_prop_row(row_map):
        return {}, "manual_prop"

    matched = match_espn_final_game(event_txt, date_txt, espn_games)
    if not matched:
        return {}, "unmatched_or_open"
    _ev, t1, t2 = matched
    label, reason = grade_espn_selection(selection_txt, market_type, t1, t2)
    if not label:
        return {}, f"espn_skip:{reason}"
    return {"status": label, "graded_at": utc_now_iso()}, f"espn_{label.lower()}"


def build_sheet_updates(
    tab_name: str,
    all_values: list[list[Any]],
    snapshot: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    header_idx, norm_headers = detect_header_row(all_values, tab_name)
    data_rows = all_values[header_idx + 1 :]
    col_map = {h: idx + 1 for idx, h in enumerate(norm_headers) if h}

    crypto_prices = extract_crypto_prices(snapshot)
    kalshi_lookup = extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))
    poly_lookup = extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))
    espn_games = extract_espn_games(snapshot.get("espn") or {})

    batch_cells: list[dict[str, Any]] = []
    manual_props: list[str] = []
    stats: dict[str, Any] = {
        "header_row_1based": header_idx + 1,
        "columns_detected": len([h for h in norm_headers if h]),
        "rows_scanned": len(data_rows),
        "open_rows": 0,
        "skipped_parlays": 0,
        "manual_prop": 0,
        "manual_prop_items": manual_props,
        "rows_updated": 0,
        "cell_updates": 0,
    }

    for offset, row in enumerate(data_rows):
        if not any(str(c).strip() for c in row):
            continue
        sheet_row_num = header_idx + 2 + offset
        row_map = {
            norm_headers[i]: (row[i] if i < len(row) else "")
            for i in range(len(norm_headers))
            if norm_headers[i]
        }
        status_val = str(get_field(row_map, "status")).strip().lower()
        if status_val not in OPEN_STATUSES:
            continue
        stats["open_rows"] += 1

        if is_parlay_row(row_map):
            stats["skipped_parlays"] += 1
            continue

        if tab_name == "SalePoints_Crypto":
            updates = evaluate_crypto_row(row_map, crypto_prices)
        elif tab_name == "SalePoints_GameDips":
            updates = evaluate_gamedip_row(row_map, espn_games)
        elif tab_name == "Arb_Snapshots":
            updates = evaluate_arb_snapshot_row(row_map, kalshi_lookup, poly_lookup)
        else:
            updates, kind = evaluate_bet_ledger_row(row_map, kalshi_lookup, poly_lookup, espn_games)
            if kind == "manual_prop":
                stats["manual_prop"] += 1
                manual_props.append(
                    f"R{sheet_row_num}: {get_field(row_map, 'event_matchup')} — {get_field(row_map, 'selection')}"
                )

        if not updates:
            continue

        row_changed = False
        for field_key, new_val in updates.items():
            col_idx = resolve_col(col_map, field_key)
            if col_idx is not None:
                a1 = f"{col_idx_to_a1(col_idx)}{sheet_row_num}"
                batch_cells.append({"range": a1, "values": [[new_val]]})
                stats["cell_updates"] += 1
                row_changed = True
        if row_changed:
            stats["rows_updated"] += 1

    return batch_cells, stats


def extract_kill_switch_teams(injuries_map: dict[str, Any]) -> set[str]:
    flagged: set[str] = set()
    for info in injuries_map.values():
        data = (info or {}).get("data")
        if not isinstance(data, dict):
            continue
        for ks in data.get("kill_switches") or []:
            if not isinstance(ks, dict):
                continue
            if "KILL_SWITCH" in str(ks.get("flag") or "").upper():
                team_norm = normalize_text(ks.get("team"))
                if team_norm:
                    flagged.add(team_norm)
    return flagged


def make_arb_dedupe_key(pm_slug: str, kalshi_ticker: str, utc_date_str: str) -> str:
    return f"{pm_slug.strip().lower()}|{kalshi_ticker.strip().lower()}|{utc_date_str[:10]}"


def extract_existing_arb_keys(all_values: list[list[Any]]) -> set[str]:
    keys: set[str] = set()
    if not all_values:
        return keys
    header_idx, norm_headers = detect_header_row(all_values, "Arb_Snapshots")
    col_map = {h: idx for idx, h in enumerate(norm_headers) if h}
    ts_i = col_map.get("timestamp")
    pm_i = col_map.get("polymarket_us_slug")
    k_i = col_map.get("kalshi_ticker")
    for row in all_values[header_idx + 1 :]:
        ts = str(row[ts_i])[:10] if ts_i is not None and ts_i < len(row) else ""
        pm = str(row[pm_i]) if pm_i is not None and pm_i < len(row) else ""
        kt = str(row[k_i]) if k_i is not None and k_i < len(row) else ""
        if pm or kt:
            keys.add(make_arb_dedupe_key(pm, kt, ts))
    return keys


def _arb_effective_depth(arb: dict[str, Any]) -> float:
    max_fill = safe_float(arb.get("max_fillable_stake_usd"))
    if max_fill is not None:
        return max_fill
    leg_depths: list[float] = []
    legs = arb.get("legs") or {}
    if isinstance(legs, dict):
        for leg in legs.values():
            if isinstance(leg, dict):
                d = safe_float(leg.get("total_book_depth_usd"))
                if d is not None:
                    leg_depths.append(d)
    return min(leg_depths) if leg_depths else 0.0


def discover_arbs_and_hedges(
    snapshot: dict[str, Any],
    *,
    min_net_roi_pct: float,
    hedge_min_roi_pct: float,
    min_depth_usd: float,
    max_hedges: int,
    run_at: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (qualifying_arbs, low_hold_hedges) formatted as Code_v2.gs arb_snapshot payloads."""
    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_items: list[dict[str, Any]] = []
    if isinstance(arbs_data, dict):
        for key in ("arbs", "near_arbs", "low_hold_pairs"):
            lst = arbs_data.get(key)
            if isinstance(lst, list):
                raw_items.extend(x for x in lst if isinstance(x, dict))

    kill_teams = extract_kill_switch_teams(snapshot.get("injuries") or {})
    date_prefix = run_at[:10]
    arbs_out: list[dict[str, Any]] = []
    hedges_out: list[dict[str, Any]] = []
    seen_local: set[str] = set()

    for arb in raw_items:
        blob = " ".join(
            str(arb.get(k) or "")
            for k in ("event_title", "kalshi_title", "polymarket_slug", "kalshi_ticker", "market_kind")
        )
        if PARLAY_PATTERN.search(blob):
            continue
        title_norm = normalize_text(blob)
        if any(team in title_norm for team in kill_teams):
            continue

        roi = safe_float(arb.get("net_roi_pct"))
        if roi is None:
            continue
        effective_depth = _arb_effective_depth(arb)
        pm_slug = str(arb.get("polymarket_slug") or "").strip()
        k_ticker = str(arb.get("kalshi_ticker") or "").strip()
        dk = make_arb_dedupe_key(pm_slug, k_ticker, date_prefix)
        if dk in seen_local:
            continue

        is_arb = roi >= min_net_roi_pct and effective_depth >= min_depth_usd
        is_hedge = (hedge_min_roi_pct <= roi < min_net_roi_pct) and effective_depth >= min_depth_usd
        if not (is_arb or is_hedge):
            continue

        if is_hedge and len(hedges_out) >= max_hedges:
            continue

        tag = "PAPER-AUTO" if is_arb else "PAPER-AUTO [HEDGE/LOW-HOLD]"
        payload = {
            "type": "arb_snapshot",
            "timestamp": run_at,
            "event_title": str(arb.get("event_title") or arb.get("kalshi_title") or "Arb"),
            "polymarket_slug": pm_slug,
            "polymarket_side": str(arb.get("polymarket_side") or "yes"),
            "kalshi_ticker": k_ticker,
            "kalshi_side": str(arb.get("kalshi_side") or "no"),
            "matched_contracts": safe_float(arb.get("matched_contracts")) or 0,
            "total_cost_usd": round(effective_depth, 2),
            "total_fees_usd": safe_float(arb.get("total_fees_usd")) or 0,
            "net_profit_usd": safe_float(arb.get("net_profit_usd")) or 0,
            "net_roi_pct": round(roi, 2),
            "liquidity_score": safe_float(arb.get("liquidity_score")) or 0,
            "fill_risk_score": safe_float(arb.get("fill_risk_score")) or 0,
            "bet_first": str(arb.get("bet_first") or ""),
            "notes": f"{tag} | hourly scan | depth=${round(effective_depth, 2)}",
            "_dedupe_key": dk,
            "_depth_usd": round(effective_depth, 2),
            "_category": "arb" if is_arb else "hedge",
        }
        seen_local.add(dk)
        if is_arb:
            arbs_out.append(payload)
        else:
            hedges_out.append(payload)

    return arbs_out, hedges_out


def discover_live_game_dips(
    snapshot: dict[str, Any],
    state: dict[str, Any],
    *,
    dip_min_cents: float,
    run_at: str,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Detect live/in-progress game contract dips >= dip_min_cents vs baseline prices."""
    kill_teams = extract_kill_switch_teams(snapshot.get("injuries") or {})
    espn_games = extract_espn_games(snapshot.get("espn") or {})
    live_games = [ev for ev in espn_games if is_espn_game_live(ev)]

    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_arbs = arbs_data.get("arbs") if isinstance(arbs_data, dict) and isinstance(arbs_data.get("arbs"), list) else []

    baselines: dict[str, float] = {
        str(k): float(v)
        for k, v in (state.get("market_baselines") or {}).items()
        if safe_float(v) is not None
    }
    updated_baselines = dict(baselines)
    seen_dip_keys = set(state.get("logged_dip_keys") or [])
    date_prefix = run_at[:10]
    dip_threshold = dip_min_cents / 100.0
    dips_out: list[dict[str, Any]] = []

    for arb in raw_arbs:
        if not isinstance(arb, dict):
            continue
        title = str(arb.get("event_title") or arb.get("kalshi_title") or "")
        if PARLAY_PATTERN.search(title):
            continue
        title_norm = normalize_text(title)
        if any(team in title_norm for team in kill_teams):
            continue

        legs = arb.get("legs") or {}
        if not isinstance(legs, dict):
            continue
        for venue_key, ticker_field in (("polymarket_us", "polymarket_slug"), ("kalshi", "kalshi_ticker")):
            leg = legs.get(venue_key)
            if not isinstance(leg, dict):
                continue
            ticker = str(arb.get(ticker_field) or "").strip()
            ask = safe_float(leg.get("best_ask"))
            if not ticker or ask is None or not (0.01 <= ask <= 0.99):
                continue

            base_key = f"{venue_key}:{ticker}"
            prev_base = baselines.get(base_key)
            if prev_base is None or ask > prev_base:
                updated_baselines[base_key] = round(ask, 4)
            if prev_base is None:
                continue

            drop = prev_base - ask
            if drop < dip_threshold:
                continue

            # Attach live ESPN score/clock if matched to an in-progress game
            matched_live = None
            for ev in live_games:
                ev_name = normalize_text(ev.get("name"))
                ev_short = normalize_text(ev.get("shortName"))
                if (ev_name and ev_name in title_norm) or (ev_short and ev_short in title_norm):
                    matched_live = ev
                    break
            if not matched_live:
                continue

            dk = f"{base_key}|{date_prefix}"
            if dk in seen_dip_keys:
                continue
            dip_cents = round(drop * 100.0, 2)
            net_ev_pct = round(((prev_base - ask) / max(ask, 0.01)) * 100.0, 2)
            dips_out.append(
                {
                    "type": "game_dip_salepoint",
                    "timestamp": run_at,
                    "sport": str(matched_live.get("_sport") or "").upper(),
                    "game": str(matched_live.get("name") or title),
                    "venue": venue_key,
                    "ticker": ticker,
                    "side": str(arb.get("polymarket_side" if venue_key == "polymarket_us" else "kalshi_side") or "yes"),
                    "dip_price": round(ask, 4),
                    "pregame_fair": round(prev_base, 4),
                    "dip_cents": dip_cents,
                    "score_clock": espn_score_clock(matched_live),
                    "injury_flag": "CLEAR",
                    "target_exit": round(min(prev_base - 0.02, 0.99), 4),
                    "net_ev_pct": net_ev_pct,
                    "notes": f"PAPER-AUTO [DIP] | dropped {dip_cents}c vs baseline",
                    "_dedupe_key": dk,
                }
            )
            seen_dip_keys.add(dk)

    return dips_out, updated_baselines


def discover_plus_ev_edges(
    snapshot: dict[str, Any],
    state: dict[str, Any],
    *,
    edge_min_pts: float,
    run_at: str,
) -> list[dict[str, Any]]:
    """Spot +EV edges >= edge_min_pts (cents) from sharp consensus / optional /edge/fairvalue."""
    kill_teams = extract_kill_switch_teams(snapshot.get("injuries") or {})
    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_arbs = arbs_data.get("arbs") if isinstance(arbs_data, dict) and isinstance(arbs_data.get("arbs"), list) else []

    seen_edge_keys = set(state.get("logged_edge_keys") or [])
    date_prefix = run_at[:10]
    edges_out: list[dict[str, Any]] = []
    min_edge_prob = edge_min_pts / 100.0

    for arb in raw_arbs:
        if not isinstance(arb, dict):
            continue
        title = str(arb.get("event_title") or arb.get("kalshi_title") or "")
        if PARLAY_PATTERN.search(title):
            continue
        title_norm = normalize_text(title)
        if any(team in title_norm for team in kill_teams):
            continue

        legs = arb.get("legs") or {}
        pm = legs.get("polymarket_us") if isinstance(legs, dict) else None
        km = legs.get("kalshi") if isinstance(legs, dict) else None
        if not (isinstance(pm, dict) and isinstance(km, dict)):
            continue

        pm_bid = safe_float(pm.get("best_bid"))
        pm_ask = safe_float(pm.get("best_ask"))
        km_bid = safe_float(km.get("best_bid"))
        km_ask = safe_float(km.get("best_ask"))
        if None in (pm_bid, pm_ask, km_bid, km_ask):
            continue

        pm_mid = (pm_bid + pm_ask) / 2.0
        km_mid = (km_bid + km_ask) / 2.0
        # Cross-venue implied consensus for PM side vs Kalshi opposite side
        km_implied_pm = 1.0 - km_mid
        fair_prob = (pm_mid + km_implied_pm) / 2.0
        edge_pm = fair_prob - pm_ask
        edge_km = (1.0 - fair_prob) - km_ask

        best_venue, best_ticker, best_price, best_fair, best_edge = None, "", 0.0, 0.0, 0.0
        if edge_pm >= min_edge_prob and edge_pm >= edge_km:
            best_venue = "polymarket_us"
            best_ticker = str(arb.get("polymarket_slug") or "")
            best_price = pm_ask
            best_fair = fair_prob
            best_edge = edge_pm
        elif edge_km >= min_edge_prob:
            best_venue = "kalshi"
            best_ticker = str(arb.get("kalshi_ticker") or "")
            best_price = km_ask
            best_fair = 1.0 - fair_prob
            best_edge = edge_km

        if not best_venue or not best_ticker:
            continue
        dk = f"{best_venue}:{best_ticker}:edge|{date_prefix}"
        if dk in seen_edge_keys:
            continue
        edge_cents = round(best_edge * 100.0, 2)
        net_ev_pct = round((best_edge / max(best_price, 0.01)) * 100.0, 2)
        edges_out.append(
            {
                "type": "game_dip_salepoint",
                "timestamp": run_at,
                "sport": str(arb.get("category") or "SPORTS").upper(),
                "game": title,
                "venue": best_venue,
                "ticker": best_ticker,
                "side": str(arb.get("polymarket_side" if best_venue == "polymarket_us" else "kalshi_side") or "yes"),
                "dip_price": round(best_price, 4),
                "pregame_fair": round(best_fair, 4),
                "dip_cents": edge_cents,
                "score_clock": "PRE/LIVE",
                "injury_flag": "CLEAR",
                "target_exit": round(min(best_fair, 0.99), 4),
                "net_ev_pct": net_ev_pct,
                "notes": f"PAPER-AUTO [EDGE] | +{edge_cents}c vs cross-venue consensus",
                "_dedupe_key": dk,
            }
        )
        seen_edge_keys.add(dk)

    return edges_out


def build_crypto_salepoint_payloads(
    snapshot: dict[str, Any],
    state: dict[str, Any],
    *,
    run_at: str,
    interval_hours: float,
    move_pct_threshold: float,
) -> tuple[list[dict[str, Any]], str]:
    prices = extract_crypto_prices(snapshot)
    if not prices:
        return [], "no_crypto_prices"

    last_log_dt = parse_iso_datetime(state.get("crypto_last_log_at"))
    now_dt = parse_iso_datetime(run_at) or utc_now()
    last_prices: dict[str, float] = {
        k: float(v) for k, v in (state.get("crypto_last_prices") or {}).items() if safe_float(v) is not None
    }

    interval_elapsed = last_log_dt is None or (now_dt - last_log_dt).total_seconds() >= interval_hours * 3600
    moved_coins: list[str] = []
    if last_prices:
        for sym, cur in prices.items():
            prev = last_prices.get(sym)
            if prev and prev > 0:
                pct = abs((cur - prev) / prev) * 100.0
                if pct >= move_pct_threshold:
                    moved_coins.append(f"{sym} {((cur - prev) / prev) * 100.0:+.2f}%")

    if not interval_elapsed and not moved_coins:
        return [], "rate_limited_no_2pct_move"

    action = "MOVE_ALERT" if (moved_coins and not interval_elapsed) else "SNAPSHOT"
    reason = "interval_elapsed" if interval_elapsed else f"move_alert:{','.join(moved_coins)}"
    payloads: list[dict[str, Any]] = []
    for sym in sorted(prices.keys()):
        spot = prices[sym]
        if action == "MOVE_ALERT":
            prev = last_prices.get(sym)
            if not prev or prev <= 0 or abs((spot - prev) / prev) * 100.0 < move_pct_threshold:
                continue
        payloads.append(
            {
                "type": "crypto_salepoint",
                "timestamp": run_at,
                "symbol": sym,
                "venue": "CoinGecko",
                "ticker": f"{sym}-USD",
                "action": action,
                "spot_price": round(spot, 6),
                "notes": f"PAPER-AUTO | {reason}",
            }
        )
    return payloads, reason


def build_webhook_payload(
    webhook_url: str, message: str, arbs: list[dict[str, Any]], run_at: str
) -> tuple[str, dict[str, Any]]:
    host = (urlparse(webhook_url).hostname or "").lower()
    if "discord.com" in host or "discordapp.com" in host:
        return "discord", {"content": message}
    if "hooks.slack.com" in host:
        return "slack", {"text": message}
    return "generic", {
        "text": message,
        "content": message,
        "run_at": run_at,
        "qualifying_arbs": arbs,
    }


def format_arb_alert_message(arbs: list[dict[str, Any]], run_at: str) -> str:
    top = arbs[:3]
    lines = [f"FlatLine Alert ({run_at}) — {len(arbs)} qualifying arb(s) [paper mode]:"]
    for a in top:
        lines.append(
            f"• {a['event_title'][:65]} | ROI {a['net_roi_pct']}% | Depth ${a['_depth_usd']} | First: {a['bet_first'] or 'n/a'}"
        )
    if len(arbs) > 3:
        lines.append(f"• +{len(arbs) - 3} more qualifying arb(s)")
    return "\n".join(lines)


def send_alert_if_qualified(
    webhook_url: str,
    qualifying_arbs: list[dict[str, Any]],
    run_at: str,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if not qualifying_arbs:
        return {"sent": False, "reason": "no_qualifying_arbs", "qualifying_count": 0}
    if not webhook_url:
        return {"sent": False, "reason": "alert_webhook_unset", "qualifying_count": len(qualifying_arbs)}

    message = format_arb_alert_message(qualifying_arbs, run_at)
    clean_arbs = [strip_internal_keys(a) for a in qualifying_arbs]
    fmt, payload = build_webhook_payload(webhook_url, message, clean_arbs, run_at)
    if dry_run:
        return {
            "sent": False,
            "reason": "dry_run",
            "format": fmt,
            "qualifying_count": len(qualifying_arbs),
            "message_preview": message[:240],
        }

    with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
        st, _data, err = fetch_json(client, "POST", webhook_url, json_body=payload, retries=1)
        return {
            "sent": err is None and 200 <= st < 300,
            "format": fmt,
            "status_code": st,
            "error": err,
            "qualifying_count": len(qualifying_arbs),
        }


def strip_internal_keys(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if not k.startswith("_")}


def post_sheet_webhook_entries(
    webhook_url: str,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    sent = 0
    errors: list[str] = []
    with httpx.Client(
        timeout=20.0,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
    ) as client:
        for entry in entries:
            clean = strip_internal_keys(entry)
            st, _data, err = fetch_json(client, "POST", webhook_url, json_body=clean, retries=1)
            if err is None and 200 <= st < 300:
                sent += 1
            else:
                errors.append(f"{clean.get('type')}: status={st} err={err}")
    return {"sent": sent, "attempted": len(entries), "errors": errors}


def sync_google_sheets(
    gsheet_id: str,
    service_account_json: str,
    snapshot: dict[str, Any],
    arb_and_hedge_rows: list[dict[str, Any]],
    dip_and_edge_rows: list[dict[str, Any]],
    crypto_payloads: list[dict[str, Any]],
    seen_arb_keys: set[str],
    *,
    dry_run: bool,
) -> tuple[dict[str, Any], list[str]]:
    import gspread
    from google.oauth2.service_account import Credentials

    creds_info = json.loads(service_account_json)
    creds = Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    gc = gspread.authorize(creds)
    book = gc.open_by_key(gsheet_id)

    tab_reports: dict[str, Any] = {}
    existing_titles = {ws.title for ws in book.worksheets()}
    newly_logged_arb_keys: list[str] = []

    for tab_name in TARGET_TABS:
        if tab_name not in existing_titles:
            tab_reports[tab_name] = {"present": False, "skipped": True}
            continue
        ws = book.worksheet(tab_name)
        all_values = ws.get_all_values()
        if not all_values:
            tab_reports[tab_name] = {"present": True, "rows_scanned": 0, "rows_updated": 0}
            continue

        cell_updates, stats = build_sheet_updates(tab_name, all_values, snapshot)
        if cell_updates and not dry_run:
            ws.batch_update(cell_updates, value_input_option="USER_ENTERED")

        appended = 0
        if tab_name == "Arb_Snapshots" and arb_and_hedge_rows:
            sheet_keys = extract_existing_arb_keys(all_values)
            combined_seen = seen_arb_keys | sheet_keys
            rows_to_append = []
            for arb in arb_and_hedge_rows:
                dk = arb["_dedupe_key"]
                if dk in combined_seen:
                    continue
                rows_to_append.append(
                    [
                        arb["timestamp"],
                        arb["event_title"],
                        arb["polymarket_slug"],
                        arb["polymarket_side"],
                        arb["kalshi_ticker"],
                        arb["kalshi_side"],
                        arb["matched_contracts"],
                        arb["total_cost_usd"],
                        arb["total_fees_usd"],
                        arb["net_profit_usd"],
                        arb["net_roi_pct"],
                        arb["liquidity_score"],
                        arb["fill_risk_score"],
                        arb["bet_first"],
                        arb["notes"],
                        "Pending",
                        "",
                        "",
                    ]
                )
                newly_logged_arb_keys.append(dk)
                combined_seen.add(dk)
            if rows_to_append and not dry_run:
                ws.append_rows(rows_to_append, value_input_option="USER_ENTERED")
            appended = len(rows_to_append)

        if tab_name == "SalePoints_GameDips" and dip_and_edge_rows:
            g_rows = [
                [
                    d["timestamp"],
                    d["sport"],
                    d["game"],
                    d["venue"],
                    d["ticker"],
                    d["side"],
                    d["dip_price"],
                    d["pregame_fair"],
                    d["dip_cents"],
                    d["score_clock"],
                    d["injury_flag"],
                    d["target_exit"],
                    d["net_ev_pct"],
                    d["notes"],
                    "Pending",
                    "",
                ]
                for d in dip_and_edge_rows
            ]
            if g_rows and not dry_run:
                ws.append_rows(g_rows, value_input_option="USER_ENTERED")
            appended = len(g_rows)

        if tab_name == "SalePoints_Crypto" and crypto_payloads:
            c_rows = [
                [
                    c["timestamp"],
                    c["symbol"],
                    c["venue"],
                    c["ticker"],
                    c["action"],
                    c["spot_price"],
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    c["notes"],
                    "Logged",
                    "",
                    "",
                    "",
                ]
                for c in crypto_payloads
            ]
            if c_rows and not dry_run:
                ws.append_rows(c_rows, value_input_option="USER_ENTERED")
            appended = len(c_rows)

        tab_reports[tab_name] = {"present": True, "dry_run": dry_run, "rows_appended": appended, **stats}

    return {"mode": "service_account", "gsheet_id": gsheet_id, "tabs": tab_reports}, newly_logged_arb_keys




# ── Polymarket US PMXN-2026-6 70% API taker rebate cutoff (v6) ──
PM_US_REBATE_EXPIRES_UTC = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
PM_US_REBATE_FRACTION = 0.70


def pm_us_rebate_multiplier(now_utc: datetime | None = None) -> tuple[float, bool]:
    """Return (fee_multiplier, rebate_active). Flips automatically to 1.00 on 2027-01-01T00:00:00Z."""
    env_override = os.getenv("PM_US_REBATE_ACTIVE", "").strip().lower()
    if env_override in ("true", "1", "yes"):
        return round(1.0 - PM_US_REBATE_FRACTION, 2), True
    if env_override in ("false", "0", "no"):
        return 1.0, False
    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt < PM_US_REBATE_EXPIRES_UTC:
        return round(1.0 - PM_US_REBATE_FRACTION, 2), True
    return 1.0, False


def track_kalshi_prop_trends(
    props: list[dict[str, Any]],
    state: dict[str, Any],
    run_at: str,
    max_width_cents: float = 2.0,
    move_alert_cents: float = 5.0,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Track rolling baselines & movers for tight-spread, high-liquidity Kalshi player props."""
    history: dict[str, dict[str, Any]] = dict(state.get("prop_trend_history") or {})
    movers: list[dict[str, Any]] = []
    for p in props:
        tk = str(p.get("ticker") or "").strip()
        if not tk:
            continue
        width = p.get("width_cents")
        try:
            w_val = float(width) if width is not None else 99.0
        except (TypeError, ValueError):
            w_val = 99.0
        if w_val > max_width_cents:
            continue
        ask = p.get("ask") if p.get("ask") is not None else p.get("yes_ask")
        try:
            ask_val = float(ask) if ask is not None else None
        except (TypeError, ValueError):
            ask_val = None
        if ask_val is None or ask_val <= 0 or ask_val >= 1:
            continue
        prev = history.get(tk)
        if prev and prev.get("last_ask") is not None:
            delta_c = round((ask_val - float(prev["last_ask"])) * 100.0, 2)
            hits = int(prev.get("hits") or 0) + 1
            if abs(delta_c) >= move_alert_cents:
                movers.append({
                    "ticker": tk,
                    "player": p.get("player"),
                    "stat": p.get("stat"),
                    "line": p.get("line"),
                    "is_protected": bool(p.get("is_protected")),
                    "prev_ask": prev["last_ask"],
                    "curr_ask": ask_val,
                    "move_cents": delta_c,
                    "width_cents": w_val,
                })
        else:
            delta_c = 0.0
            hits = 1
        history[tk] = {
            "player": p.get("player"),
            "stat": p.get("stat"),
            "line": p.get("line"),
            "is_protected": bool(p.get("is_protected")),
            "last_ask": round(ask_val, 4),
            "last_move_cents": delta_c,
            "width_cents": w_val,
            "hits": hits,
            "updated_at": run_at,
        }
    # Keep state lean (cap 500 tracked props)
    if len(history) > 500:
        history = dict(list(history.items())[-500:])
    return history, movers

def calc_venue_fee_usd(venue: str, contracts: float, price: float) -> float:
    """Exact 2026 venue fees: Kalshi ceil(0.07*C*P*(1-P)), Polymarket US 0.0695*C*p*(1-p)."""
    p = max(0.001, min(0.999, float(price)))
    c = max(0.0, float(contracts))
    v = venue.strip().lower()
    if "kalshi" in v:
        return math.ceil(0.07 * c * p * (1.0 - p) * 100.0) / 100.0
    if "poly" in v:
        mult, _ = pm_us_rebate_multiplier()
        return round(0.0695 * c * p * (1.0 - p) * mult, 4)
    return 0.0


def update_trend_history(
    snapshot: dict[str, Any],
    state: dict[str, Any],
    *,
    run_at: str,
) -> dict[str, dict[str, Any]]:
    """Update rolling price baselines, move %, and hit counts across hourly runs."""
    trends: dict[str, dict[str, Any]] = dict(state.get("trend_history") or {})
    observed: list[tuple[str, float]] = []

    for sym, spot in extract_crypto_prices(snapshot).items():
        if spot > 0:
            observed.append((f"crypto:{sym}", spot))

    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_arbs = arbs_data.get("arbs") if isinstance(arbs_data, dict) and isinstance(arbs_data.get("arbs"), list) else []
    for arb in raw_arbs:
        if not isinstance(arb, dict):
            continue
        legs = arb.get("legs") or {}
        if not isinstance(legs, dict):
            continue
        for venue_key, field_name in (("polymarket_us", "polymarket_slug"), ("kalshi", "kalshi_ticker")):
            leg = legs.get(venue_key)
            ticker = str(arb.get(field_name) or "").strip()
            ask = safe_float(leg.get("best_ask")) if isinstance(leg, dict) else None
            if ticker and ask is not None and 0.01 <= ask <= 0.99:
                observed.append((f"{venue_key}:{ticker}", ask))

    for key, price in observed:
        prev = trends.get(key) or {}
        first_price = safe_float(prev.get("first_price")) or price
        hits = int(prev.get("hits") or 0) + 1
        move_pct = ((price - first_price) / first_price) * 100.0 if first_price > 0 else 0.0
        trends[key] = {
            "first_price": round(first_price, 6),
            "last_price": round(price, 6),
            "move_pct": round(move_pct, 3),
            "hits": hits,
            "updated_at": run_at,
        }
    return trends


def compute_paper_order_sizing(
    *,
    venue: str,
    entry_price: float,
    fair_prob: float,
    bankroll_usd: float,
    max_order_usd: float,
    daily_loss_stop_usd: float,
    daily_paper_pnl_usd: float,
    max_stake_cap_pct: float = 5.0,
    kelly_fraction: float = 0.25,
) -> dict[str, Any]:
    """Compute Quarter-Kelly paper stake capped by 5% bankroll and $5-$10 micro-live limit."""
    p = max(0.01, min(0.99, float(entry_price)))
    q_win = max(0.01, min(0.99, float(fair_prob)))
    if daily_paper_pnl_usd <= -abs(daily_loss_stop_usd):
        return {
            "status": "BLOCKED_DAILY_STOP",
            "stake_usd": 0.0,
            "contracts": 0.0,
            "est_fee_usd": 0.0,
            "full_kelly_pct": 0.0,
            "quarter_kelly_usd": 0.0,
        }

    # Binary contract decimal odds b = (1 - p) / p
    b = (1.0 - p) / p
    raw_kelly = ((b * q_win) - (1.0 - q_win)) / b if b > 0 else 0.0
    full_kelly_pct = max(0.0, raw_kelly * 100.0)
    qk_usd = bankroll_usd * max(0.0, raw_kelly) * kelly_fraction
    cap_5pct = bankroll_usd * (max_stake_cap_pct / 100.0)
    capped_usd = min(qk_usd, cap_5pct, max_order_usd)
    if capped_usd > 0 and capped_usd < 5.0 and max_order_usd >= 5.0:
        capped_usd = min(5.0, cap_5pct, max_order_usd)

    stake = round(capped_usd, 2)
    contracts = round(stake / p, 2) if stake > 0 else 0.0
    est_fee = calc_venue_fee_usd(venue, contracts, p) if contracts > 0 else 0.0
    return {
        "status": "PAPER_ORDER_READY" if stake > 0 else "SKIP_NO_EDGE",
        "stake_usd": stake,
        "contracts": contracts,
        "est_fee_usd": est_fee,
        "full_kelly_pct": round(full_kelly_pct, 2),
        "quarter_kelly_usd": round(qk_usd, 2),
    }


def build_paper_order_queue(
    arbs: list[dict[str, Any]],
    hedges: list[dict[str, Any]],
    dips: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    *,
    bankroll_usd: float,
    max_order_usd: float,
    daily_loss_stop_usd: float,
    daily_paper_pnl_usd: float,
) -> list[dict[str, Any]]:
    """Build strictly paper-only PAPER_ORDER_READY queue entries and annotate Notes."""
    queue: list[dict[str, Any]] = []

    for item in arbs + hedges:
        roi = safe_float(item.get("net_roi_pct")) or 0.0
        implied_fair = min(0.99, max(0.01, 0.50 + max(0.0, roi) / 200.0))
        sizing = compute_paper_order_sizing(
            venue=str(item.get("bet_first") or "kalshi"),
            entry_price=0.50,
            fair_prob=implied_fair,
            bankroll_usd=bankroll_usd,
            max_order_usd=max_order_usd,
            daily_loss_stop_usd=daily_loss_stop_usd,
            daily_paper_pnl_usd=daily_paper_pnl_usd,
        )
        if item["_category"] == "arb":
            # Guaranteed positive arb leg: enforce micro-live cap directly
            stake = round(min(max_order_usd, bankroll_usd * 0.05), 2)
            sizing["status"] = "PAPER_ORDER_READY" if daily_paper_pnl_usd > -abs(daily_loss_stop_usd) else "BLOCKED_DAILY_STOP"
            sizing["stake_usd"] = stake if sizing["status"] == "PAPER_ORDER_READY" else 0.0
            sizing["contracts"] = round(stake / 0.50, 2) if sizing["stake_usd"] > 0 else 0.0
            sizing["est_fee_usd"] = round(
                calc_venue_fee_usd("kalshi", sizing["contracts"], 0.50)
                + calc_venue_fee_usd("polymarket_us", sizing["contracts"], 0.50),
                4,
            )
        if sizing["status"] == "PAPER_ORDER_READY":
            item["notes"] = f"{item['notes']} | {sizing['status']} ${sizing['stake_usd']} fee=${sizing['est_fee_usd']}"
            queue.append({
                "kind": item["_category"],
                "title": item["event_title"],
                "kalshi_ticker": item["kalshi_ticker"],
                "polymarket_slug": item["polymarket_slug"],
                **sizing,
            })

    for item in dips + edges:
        entry_p = safe_float(item.get("dip_price")) or 0.50
        fair_p = safe_float(item.get("pregame_fair")) or entry_p
        sizing = compute_paper_order_sizing(
            venue=str(item.get("venue") or "kalshi"),
            entry_price=entry_p,
            fair_prob=fair_p,
            bankroll_usd=bankroll_usd,
            max_order_usd=max_order_usd,
            daily_loss_stop_usd=daily_loss_stop_usd,
            daily_paper_pnl_usd=daily_paper_pnl_usd,
        )
        if sizing["status"] == "PAPER_ORDER_READY":
            item["notes"] = f"{item['notes']} | {sizing['status']} ${sizing['stake_usd']} fee=${sizing['est_fee_usd']}"
            queue.append({
                "kind": "dip" if "[DIP]" in item.get("notes", "") else "edge",
                "title": item["game"],
                "venue": item["venue"],
                "ticker": item["ticker"],
                **sizing,
            })

    return queue

def main() -> int:
    guardrails = enforce_guardrails()
    proxy_base_url = os.getenv("PROXY_BASE_URL", DEFAULT_PROXY_BASE_URL).strip()
    gsheet_id = os.getenv("GSHEET_ID", DEFAULT_GSHEET_ID).strip()
    sa_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_webhook_url = os.getenv("GSHEET_WEBHOOK_URL", "").strip()
    alert_webhook_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    state_path = Path(os.getenv("STATE_FILE", DEFAULT_STATE_FILE))

    min_net_roi_pct = safe_float(os.getenv("AUTO_LOG_MIN_ROI_PCT") or os.getenv("MIN_NET_ROI_PCT"))
    if min_net_roi_pct is None:
        min_net_roi_pct = 0.5
    hedge_min_roi_pct = safe_float(os.getenv("HEDGE_MIN_ROI_PCT"))
    if hedge_min_roi_pct is None:
        hedge_min_roi_pct = -1.5
    min_depth_usd = safe_float(os.getenv("MIN_DEPTH_USD"))
    if min_depth_usd is None:
        min_depth_usd = 25.0
    max_hedges = int(safe_float(os.getenv("MAX_HEDGES_PER_RUN")) or 5)
    dip_min_cents = safe_float(os.getenv("DIP_MIN_CENTS"))
    if dip_min_cents is None:
        dip_min_cents = 8.0
    edge_min_pts = safe_float(os.getenv("EDGE_MIN_PTS"))
    if edge_min_pts is None:
        edge_min_pts = 2.0
    auto_log_crypto = env_bool("AUTO_LOG_CRYPTO", default=True)
    crypto_interval_hours = safe_float(os.getenv("CRYPTO_LOG_INTERVAL_HOURS")) or 6.0
    crypto_move_pct = safe_float(os.getenv("CRYPTO_MOVE_PCT")) or 2.0
    bankroll_usd = safe_float(os.getenv("BANKROLL_USD")) or 1000.0
    max_order_usd = safe_float(os.getenv("MAX_ORDER_USD")) or 10.0
    daily_loss_stop_usd = safe_float(os.getenv("DAILY_LOSS_STOP_USD")) or 25.0
    dry_run = env_bool("DRY_RUN", default=False)

    state = load_state(state_path)
    seen_arb_keys = set(state.get("logged_arb_keys") or [])

    snapshot = poll_proxy(proxy_base_url)
    run_at = utc_now_iso()

    # 1 & 2. Arbs + Low-Hold Hedges
    qualifying_arbs, hedge_rows = discover_arbs_and_hedges(
        snapshot,
        min_net_roi_pct=min_net_roi_pct,
        hedge_min_roi_pct=hedge_min_roi_pct,
        min_depth_usd=min_depth_usd,
        max_hedges=max_hedges,
        run_at=run_at,
    )
    fresh_arbs = [a for a in qualifying_arbs if a["_dedupe_key"] not in seen_arb_keys]
    fresh_hedges = [h for h in hedge_rows if h["_dedupe_key"] not in seen_arb_keys]
    arb_and_hedge_rows = fresh_arbs + fresh_hedges

    # 3. Live Game Dips
    dip_rows, updated_baselines = discover_live_game_dips(
        snapshot, state, dip_min_cents=dip_min_cents, run_at=run_at
    )

    # 4. +EV Edges
    edge_rows = discover_plus_ev_edges(
        snapshot, state, edge_min_pts=edge_min_pts, run_at=run_at
    )
    dip_and_edge_rows = dip_rows + edge_rows

    # 5. Crypto 9-coin snapshots / >=2% moves
    crypto_payloads: list[dict[str, Any]] = []
    crypto_reason = "disabled"
    if auto_log_crypto:
        crypto_payloads, crypto_reason = build_crypto_salepoint_payloads(
            snapshot,
            state,
            run_at=run_at,
            interval_hours=crypto_interval_hours,
            move_pct_threshold=crypto_move_pct,
        )

    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_arbs_cnt = len(arbs_data.get("arbs") or []) if isinstance(arbs_data, dict) else 0
    # Trend tracking & strictly paper-only order queue
    updated_trends = update_trend_history(snapshot, state, run_at=run_at)
    # v6: Track rolling baselines & >=5c movers across tight-spread Kalshi player props
    live_props_list: list[dict[str, Any]] = []
    try:
        with httpx.Client(timeout=25.0) as _pc:
            _pr = _pc.get(f"{proxy_base_url.rstrip('/')}/props", params={"sport": "all", "stat": "all", "limit": 100})
            if _pr.status_code == 200:
                _pd = _pr.json()
                live_props_list = list(_pd.get("props") or []) if isinstance(_pd, dict) else []
    except Exception:
        live_props_list = []
    updated_prop_trends, prop_movers = track_kalshi_prop_trends(live_props_list, state, run_at=run_at)
    rebate_mult, rebate_on = pm_us_rebate_multiplier()
    daily_paper_pnl = float(safe_float(state.get("daily_paper_pnl_usd")) or 0.0)
    paper_orders = build_paper_order_queue(
        fresh_arbs,
        fresh_hedges,
        dip_rows,
        edge_rows,
        bankroll_usd=bankroll_usd,
        max_order_usd=max_order_usd,
        daily_loss_stop_usd=daily_loss_stop_usd,
        daily_paper_pnl_usd=daily_paper_pnl,
    )

    edge_fv_info = snapshot.get("edge_fairvalue") or {}
    edge_fv_status = edge_fv_info.get("status")
    ops_info = snapshot.get("ops_status") or {}
    ops_data = ops_info.get("data") if isinstance(ops_info.get("data"), dict) else {}

    summary: dict[str, Any] = {
        "version": "v6.1",
        "run_at": run_at,
        "guardrails": guardrails,
        "discovery_config": {
            "min_net_roi_pct": min_net_roi_pct,
            "hedge_min_roi_pct": hedge_min_roi_pct,
            "min_depth_usd": min_depth_usd,
            "max_hedges": max_hedges,
            "dip_min_cents": dip_min_cents,
            "edge_min_pts": edge_min_pts,
            "auto_log_crypto": auto_log_crypto,
        },
        "proxy_summary": {
            "health_status": (snapshot.get("health") or {}).get("status"),
            "ops_status_http": ops_info.get("status"),
            "proxy_version": ops_data.get("version"),
            "pm_us_rebate_active": ops_data.get("pm_us_rebate_active"),
            "pm_us_rebate_days_left": ops_data.get("pm_us_rebate_days_left"),
            "mm_state_backend": ops_data.get("mm_state_backend"),
            "sharp_api_configured": ops_data.get("sharp_api_configured"),
            "odds_api_configured": ops_data.get("odds_api_configured"),
            "cors_restricted": ops_data.get("cors_restricted"),
            "crypto_symbols_live": sorted(extract_crypto_prices(snapshot).keys()),
            "espn_games_seen": len(extract_espn_games(snapshot.get("espn") or {})),
            "injury_kill_switch_teams_count": len(extract_kill_switch_teams(snapshot.get("injuries") or {})),
            "kalshi_markets_seen": len(extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))),
            "polymarket_markets_seen": len(extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))),
            "arbs_seen": raw_arbs_cnt,
            "edge_fairvalue_status": edge_fv_status,
            "edge_fairvalue_note": edge_fv_info.get("note"),
            "alerts_check_status": (snapshot.get("alerts_check") or {}).get("status"),
            "endpoint_errors": snapshot.get("errors", []),
        },
        "trend_summary": {
            "trends_tracked": len(updated_trends),
            "props_tracked": len(updated_prop_trends),
            "prop_movers_detected": len(prop_movers),
            "prop_movers": prop_movers[:10],
            "pm_us_rebate_active": rebate_on,
            "pm_us_rebate_multiplier": rebate_mult,
            "dips_detected": len(dip_rows),
            "edges_detected": len(edge_rows),
            "hedges_detected": len(fresh_hedges),
            "arbs_detected": len(fresh_arbs),
            "paper_orders_queued": len(paper_orders),
        },
        "paper_sizing_config": {
            "bankroll_usd": bankroll_usd,
            "kelly_fraction": 0.25,
            "max_stake_cap_pct": 5.0,
            "max_order_usd": max_order_usd,
            "daily_loss_stop_usd": daily_loss_stop_usd,
        },
        "paper_orders": paper_orders,
        "auto_discovery": {
            "arbs_to_log": len(fresh_arbs),
            "hedges_to_log": len(fresh_hedges),
            "live_dips_to_log": len(dip_rows),
            "plus_ev_edges_to_log": len(edge_rows),
            "crypto_snapshots_to_log": len(crypto_payloads),
            "crypto_reason": crypto_reason,
        },
        "sheets_sync": None,
        "alert_delivery": send_alert_if_qualified(
            alert_webhook_url, qualifying_arbs, run_at, dry_run=dry_run
        ),
    }

    if sa_json:
        try:
            sync_result, logged_arb_keys = sync_google_sheets(
                gsheet_id,
                sa_json,
                snapshot,
                arb_and_hedge_rows,
                dip_and_edge_rows,
                crypto_payloads,
                seen_arb_keys,
                dry_run=dry_run,
            )
            summary["sheets_sync"] = sync_result
            if not dry_run:
                state["market_baselines"] = updated_baselines
                state["trend_history"] = updated_trends
                state["prop_trend_history"] = updated_prop_trends
                if logged_arb_keys:
                    state["logged_arb_keys"] = list(seen_arb_keys | set(logged_arb_keys))
                if dip_rows:
                    state["logged_dip_keys"] = list(set(state.get("logged_dip_keys") or []) | {d["_dedupe_key"] for d in dip_rows})
                if edge_rows:
                    state["logged_edge_keys"] = list(set(state.get("logged_edge_keys") or []) | {e["_dedupe_key"] for e in edge_rows})
                if crypto_payloads:
                    state["crypto_last_log_at"] = run_at
                    state["crypto_last_prices"] = extract_crypto_prices(snapshot)
                save_state(state_path, state)
        except Exception as exc:
            summary["sheets_sync"] = {"mode": "service_account", "error": f"{type(exc).__name__}: {exc}"}
    elif sheet_webhook_url and not dry_run:
        entries = arb_and_hedge_rows + dip_and_edge_rows + crypto_payloads
        if entries:
            res = post_sheet_webhook_entries(sheet_webhook_url, entries)
            summary["sheets_sync"] = {"mode": "webhook", "result": res}
            if res["sent"] > 0 and not res["errors"]:
                state["market_baselines"] = updated_baselines
                state["trend_history"] = updated_trends
                state["prop_trend_history"] = updated_prop_trends
                state["logged_arb_keys"] = list(seen_arb_keys | {a["_dedupe_key"] for a in arb_and_hedge_rows})
                state["logged_dip_keys"] = list(set(state.get("logged_dip_keys") or []) | {d["_dedupe_key"] for d in dip_rows})
                state["logged_edge_keys"] = list(set(state.get("logged_edge_keys") or []) | {e["_dedupe_key"] for e in edge_rows})
                if crypto_payloads:
                    state["crypto_last_log_at"] = run_at
                    state["crypto_last_prices"] = extract_crypto_prices(snapshot)
                save_state(state_path, state)
        else:
            state["market_baselines"] = updated_baselines
            state["trend_history"] = updated_trends
            state["prop_trend_history"] = updated_prop_trends
            save_state(state_path, state)
            summary["sheets_sync"] = {"mode": "webhook", "result": {"sent": 0, "reason": "nothing_new_to_log"}}
    else:
        summary["sheets_sync"] = {
            "mode": "dry_run",
            "reason": "DRY_RUN=true" if dry_run else "Neither GOOGLE_SERVICE_ACCOUNT_JSON nor GSHEET_WEBHOOK_URL is set.",
            "target_tabs": list(TARGET_TABS),
            "gsheet_id": gsheet_id,
            "would_log_arbs": [strip_internal_keys(a) for a in fresh_arbs],
            "would_log_hedges": [strip_internal_keys(h) for h in fresh_hedges],
            "would_log_dips": [strip_internal_keys(d) for d in dip_rows],
            "would_log_edges": [strip_internal_keys(e) for e in edge_rows],
            "would_log_crypto_count": len(crypto_payloads),
        }

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
