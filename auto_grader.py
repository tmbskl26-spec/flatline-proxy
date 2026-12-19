#!/usr/bin/env python3
"""FlatLine Hourly Auto-Grader v3 (schema-aligned, ESPN auto-matcher, push alerts).

Upgrades over auto_grader_v2.py:
  1. ESPN final-score auto-matcher for `Bet Ledger` (Row 5, B5:R5):
       - For Pending/Open rows with no Kalshi ticker or Polymarket US slug,
         matches finished (FINAL) ESPN games conservatively by matchup & date.
       - Auto-grades moneylines, spreads, and game totals (Win / Loss / Push)
         with exact numeric guards (never guesses on ambiguous matches).
       - Explicitly skips player props (tracked under `manual_prop` in JSON summary).
  2. Filtered push alerts via ALERT_WEBHOOK_URL (Discord / Slack / generic JSON):
       - Polls live /arbs and /espn/injuries/{sport}.
       - Sends at most ONE concise alert per run when >=1 qualifying arb clears
         MIN_NET_ROI_PCT (default 0.5), MIN_DEPTH_USD (default 25.0), and has no
         active injury KILL_SWITCH risk for either team.
       - Never logs or leaks ALERT_WEBHOOK_URL. Skips cleanly when unset.
  3. Full v2 schema alignment across all 4 live tabs:
       - Bet Ledger (Row 5, B5:R5, blank Col A)
       - SalePoints_Crypto (A1:Q1)
       - SalePoints_GameDips (A1:P1)
       - Arb_Snapshots (A1:R1)

Guardrails:
  - EXECUTION_MODE=paper only.
  - Polymarket US (gateway.polymarket.us) + Kalshi v2 only.
  - Zero parlays / combos / SGPs / KXMVECROSSCATEGORY.
  - Zero hardcoded API keys or secrets.
  - Safe dry-run JSON summary if no Sheet secret is configured.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

DEFAULT_PROXY_BASE_URL = (
    "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io"
)
DEFAULT_GSHEET_ID = "1ucTNnGoLF1Hq9AjUv3NVwdviM7EbXjZiqccblLRBrwQ"
TARGET_TABS = (
    "Bet Ledger",
    "SalePoints_Crypto",
    "SalePoints_GameDips",
    "Arb_Snapshots",
)
SPORTS = ("nba", "nfl", "cbb", "cfb", "nhl", "soccer")
INJURY_SPORTS = ("nba", "nfl", "nhl")
POLYMARKET_US_HOST = "gateway.polymarket.us"
USER_AGENT = "FlatLine-AutoGrader/3.0 (paper-mode; GitHub-Actions)"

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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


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
    return {
        "execution_mode": execution_mode,
        "polymarket_us_host": polymarket_host,
        "allow_parlays": "false",
    }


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
        "crypto_spot": None,
        "espn": {},
        "injuries": {},
        "kalshi_markets": None,
        "polymarket_markets": None,
        "arbs": None,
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

        st, data, err = fetch_json(
            client,
            "POST",
            f"{base}/alerts/check",
            json_body={"source": "github_actions_hourly_v3", "execution_mode": "paper"},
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
    """Return (team_a, team_b) dicts with score and alias set for a finished ESPN event."""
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
    """Conservatively match a Bet Ledger matchup + optional date to ONE final ESPN game."""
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

    # Never guess on ambiguous multiple matches
    if len(candidates) != 1:
        return None
    return candidates[0]


def grade_espn_selection(
    selection: str,
    market_type: str,
    t1: dict[str, Any],
    t2: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Grade straight moneyline, spread, or game total against final scores.

    Returns (status_label, reason) where status_label is 'Win' | 'Loss' | 'Push' | None.
    """
    sel = selection.strip()
    if not sel:
        return None, "empty_selection"
    sel_clean = re.sub(r"\s*\([^)]*\)\s*$", "", sel).strip()
    mt = market_type.strip().lower()

    # 1. Total (Over / Under X.5)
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

    # 2. Spread (Team Name +/-X.5)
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

    # 3. Moneyline (Team Name [ML | Moneyline])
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
    """Return (updates_dict, classification) for a pending Bet Ledger row."""
    venue = str(get_field(row_map, "venue")).strip().lower()
    event_txt = str(get_field(row_map, "event_matchup")).strip()
    selection_txt = str(get_field(row_map, "selection")).strip()
    market_type = str(get_field(row_map, "market_type")).strip()
    date_txt = str(get_field(row_map, "date")).strip()
    if not event_txt and not selection_txt:
        return {}, "empty"

    # 1. Direct Kalshi / Polymarket US ticker/slug settlement check
    tokens = re.findall(r"[A-Za-z0-9\-_]{8,}", f"{event_txt} {selection_txt}")
    for tok in tokens:
        low = tok.lower()
        mkt = None
        if "kalshi" in venue:
            mkt = kalshi_lookup.get(low)
        elif "poly" in venue:
            mkt = poly_lookup.get(low)
        else:
            mkt = kalshi_lookup.get(low) or poly_lookup.get(low)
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

    # 2. Explicitly skip player props (never auto-overwrite Win/Loss!)
    if is_player_prop_row(row_map):
        return {}, "manual_prop"

    # 3. ESPN final-score auto-matcher for moneylines, spreads, and game totals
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
    """Collect normalized team names with active injury KILL_SWITCH flags."""
    flagged: set[str] = set()
    for info in injuries_map.values():
        data = (info or {}).get("data")
        if not isinstance(data, dict):
            continue
        for ks in data.get("kill_switches") or []:
            if not isinstance(ks, dict):
                continue
            flag = str(ks.get("flag") or "").upper()
            if "KILL_SWITCH" in flag:
                team_norm = normalize_text(ks.get("team"))
                if team_norm:
                    flagged.add(team_norm)
    return flagged


def filter_alertable_arbs(
    snapshot: dict[str, Any],
    *,
    min_net_roi_pct: float,
    min_depth_usd: float,
) -> list[dict[str, Any]]:
    """Return qualifying live arbs clearing ROI, depth, parlay, and injury kill-switch filters."""
    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_arbs = arbs_data.get("arbs") if isinstance(arbs_data, dict) else []
    if not isinstance(raw_arbs, list):
        return []

    kill_teams = extract_kill_switch_teams(snapshot.get("injuries") or {})
    qualifying: list[dict[str, Any]] = []

    for arb in raw_arbs:
        if not isinstance(arb, dict):
            continue
        blob = " ".join(
            str(arb.get(k) or "")
            for k in ("event_title", "kalshi_title", "polymarket_slug", "kalshi_ticker", "market_kind")
        )
        if PARLAY_PATTERN.search(blob):
            continue

        roi = safe_float(arb.get("net_roi_pct"))
        if roi is None or roi < min_net_roi_pct:
            continue

        max_fill = safe_float(arb.get("max_fillable_stake_usd"))
        leg_depths: list[float] = []
        legs = arb.get("legs") or {}
        if isinstance(legs, dict):
            for leg in legs.values():
                if isinstance(leg, dict):
                    d = safe_float(leg.get("total_book_depth_usd"))
                    if d is not None:
                        leg_depths.append(d)
        effective_depth = max_fill if max_fill is not None else (min(leg_depths) if leg_depths else 0.0)
        if effective_depth < min_depth_usd:
            continue

        title_norm = normalize_text(blob)
        if any(team in title_norm for team in kill_teams):
            continue

        qualifying.append(
            {
                "event_title": str(arb.get("event_title") or arb.get("kalshi_title") or "Arb"),
                "kalshi_ticker": str(arb.get("kalshi_ticker") or ""),
                "polymarket_slug": str(arb.get("polymarket_slug") or ""),
                "net_roi_pct": round(roi, 2),
                "depth_usd": round(effective_depth, 2),
                "bet_first": str(arb.get("bet_first") or ""),
            }
        )
    return qualifying


def build_webhook_payload(webhook_url: str, message: str, arbs: list[dict[str, Any]], run_at: str) -> tuple[str, dict[str, Any]]:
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
            f"• {a['event_title'][:65]} | ROI {a['net_roi_pct']}% | Depth ${a['depth_usd']} | First: {a['bet_first'] or 'n/a'}"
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
    """Send at most one concise alert per run. Never logs or returns the webhook URL."""
    if not qualifying_arbs:
        return {"sent": False, "reason": "no_qualifying_arbs", "qualifying_count": 0}
    if not webhook_url:
        return {"sent": False, "reason": "alert_webhook_unset", "qualifying_count": len(qualifying_arbs)}

    message = format_arb_alert_message(qualifying_arbs, run_at)
    fmt, payload = build_webhook_payload(webhook_url, message, qualifying_arbs, run_at)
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


def sync_google_sheets(
    gsheet_id: str,
    service_account_json: str,
    snapshot: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any]:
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
        tab_reports[tab_name] = {"present": True, "dry_run": dry_run, **stats}

    return {"mode": "service_account", "gsheet_id": gsheet_id, "tabs": tab_reports}


def summarize_endpoint_counts(snapshot: dict[str, Any], qualifying_arbs: list[dict[str, Any]]) -> dict[str, Any]:
    arbs_data = (snapshot.get("arbs") or {}).get("data") or {}
    raw_arbs = arbs_data.get("arbs") if isinstance(arbs_data, dict) and isinstance(arbs_data.get("arbs"), list) else []
    kill_teams = extract_kill_switch_teams(snapshot.get("injuries") or {})
    return {
        "health_status": (snapshot.get("health") or {}).get("status"),
        "crypto_symbols_live": sorted(extract_crypto_prices(snapshot).keys()),
        "espn_games_seen": len(extract_espn_games(snapshot.get("espn") or {})),
        "injury_kill_switch_teams_count": len(kill_teams),
        "kalshi_markets_seen": len(
            extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))
        ),
        "polymarket_markets_seen": len(
            extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))
        ),
        "arbs_seen": len(raw_arbs),
        "arbs_qualifying_for_alert": len(qualifying_arbs),
        "alerts_check_status": (snapshot.get("alerts_check") or {}).get("status"),
        "endpoint_errors": snapshot.get("errors", []),
    }


def main() -> int:
    guardrails = enforce_guardrails()
    proxy_base_url = os.getenv("PROXY_BASE_URL", DEFAULT_PROXY_BASE_URL).strip()
    gsheet_id = os.getenv("GSHEET_ID", DEFAULT_GSHEET_ID).strip()
    sa_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_webhook_url = os.getenv("GSHEET_WEBHOOK_URL", "").strip()
    alert_webhook_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    min_net_roi_pct = safe_float(os.getenv("MIN_NET_ROI_PCT"))
    if min_net_roi_pct is None:
        min_net_roi_pct = 0.5
    min_depth_usd = safe_float(os.getenv("MIN_DEPTH_USD"))
    if min_depth_usd is None:
        min_depth_usd = 25.0
    dry_run = os.getenv("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}

    snapshot = poll_proxy(proxy_base_url)
    run_at = utc_now_iso()
    qualifying_arbs = filter_alertable_arbs(
        snapshot, min_net_roi_pct=min_net_roi_pct, min_depth_usd=min_depth_usd
    )

    summary: dict[str, Any] = {
        "version": "v3",
        "run_at": run_at,
        "guardrails": guardrails,
        "alert_thresholds": {
            "min_net_roi_pct": min_net_roi_pct,
            "min_depth_usd": min_depth_usd,
        },
        "proxy_summary": summarize_endpoint_counts(snapshot, qualifying_arbs),
        "sheets_sync": None,
        "alert_delivery": send_alert_if_qualified(
            alert_webhook_url, qualifying_arbs, run_at, dry_run=dry_run
        ),
    }

    if sa_json:
        try:
            summary["sheets_sync"] = sync_google_sheets(
                gsheet_id, sa_json, snapshot, dry_run=dry_run
            )
        except Exception as exc:
            summary["sheets_sync"] = {
                "mode": "service_account",
                "error": f"{type(exc).__name__}: {exc}",
            }
    elif sheet_webhook_url and not dry_run:
        with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
            st, _data, err = fetch_json(
                client,
                "POST",
                sheet_webhook_url,
                json_body={
                    "type": "hourly_auto_grade",
                    "execution_mode": "paper",
                    "timestamp": run_at,
                    "proxy_summary": summary["proxy_summary"],
                    "tabs": list(TARGET_TABS),
                },
                retries=1,
            )
            summary["sheets_sync"] = {"mode": "webhook", "status_code": st, "error": err}
    else:
        summary["sheets_sync"] = {
            "mode": "dry_run",
            "reason": (
                "DRY_RUN=true"
                if dry_run
                else "Neither GOOGLE_SERVICE_ACCOUNT_JSON nor GSHEET_WEBHOOK_URL is set."
            ),
            "target_tabs": list(TARGET_TABS),
            "gsheet_id": gsheet_id,
        }

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
