#!/usr/bin/env python3
"""FlatLine Hourly Auto-Grader v2 (exact live schema alignment, paper mode).

Fixes every schema mismatch between auto_grader.py, the live EdgeForce Google Sheet
(1ucTNnGoLF1Hq9AjUv3NVwdviM7EbXjZiqccblLRBrwQ), and Code_v2.gs:
  - Auto-detects header row per tab (Row 1 for the 3 new tabs; Row 5 / B5:R5 with
    blank Col A for Bet Ledger).
  - Exact live column name matching:
      * SalePoints_Crypto: Target Exit, Stop Loss, Spot Price
        (+ optional Status, Result, Settled Price, Graded At)
      * SalePoints_GameDips: Game / Match (+ optional Status, Graded At)
      * Arb_Snapshots: split Polymarket US Slug + Kalshi Ticker
        (+ optional Status, Result, Graded At)
      * Bet Ledger: Date..Notes (17 cols, B:R), Event / Matchup, Selection,
        Status values Win / Loss / Pending / Push / Void
  - Surgical A1 batch_update only on changed cells (never touches unrelated rows or formulas).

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
from datetime import datetime, timezone
from typing import Any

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
POLYMARKET_US_HOST = "gateway.polymarket.us"
USER_AGENT = "FlatLine-AutoGrader/2.0 (paper-mode; GitHub-Actions)"

OPEN_STATUSES = {"open", "pending", "live", "ungraded", "active", ""}
PARLAY_PATTERN = re.compile(
    r"(kxmvecrosscategory|\bparlay\b|\bcombo\b|\bsgp\b|multi[- ]?leg|same[- ]?game\s+parlay)",
    re.I,
)

# Canonical field -> accepted normalized header aliases matching exact live Sheet columns
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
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


def col_idx_to_a1(index_1based: int) -> str:
    """Convert 1-based column index to A1 column letters (1 -> A, 2 -> B, 27 -> AA)."""
    letters = []
    n = index_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def detect_header_row(all_values: list[list[Any]], tab_name: str) -> tuple[int, list[str]]:
    """Return (0-based header row index, normalized headers).

    Handles Row 5 / B5:R5 (blank Col A) on Bet Ledger and Row 1 on the 3 new tabs.
    """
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
        "market",
        "bet_type",
        "type",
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
        "kalshi_markets": None,
        "polymarket_markets": None,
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

        st, data, err = fetch_json(client, "GET", f"{base}/kalshi/markets")
        results["kalshi_markets"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/kalshi/markets status={st} err={err}")

        st, data, err = fetch_json(client, "GET", f"{base}/polymarket/markets")
        results["polymarket_markets"] = {"status": st, "data": data, "error": err}
        if err or st != 200:
            results["errors"].append(f"/polymarket/markets status={st} err={err}")

        st, data, err = fetch_json(
            client,
            "POST",
            f"{base}/alerts/check",
            json_body={"source": "github_actions_hourly_v2", "execution_mode": "paper"},
            retries=1,
        )
        results["alerts_check"] = {"status": st, "data": data, "error": err}

    return results


def extract_crypto_prices(snapshot: dict[str, Any]) -> dict[str, float]:
    """Parse CoinGecko prices_usd (and fallback prices/top-level shapes)."""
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


def evaluate_crypto_row(
    row_map: dict[str, Any], crypto_prices: dict[str, float]
) -> dict[str, Any]:
    """Match SalePoints_Crypto live headers: Symbol, Spot Price, Target Exit, Stop Loss."""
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
    """Match SalePoints_GameDips live header: Game / Match."""
    query = str(get_field(row_map, "game_match")).strip().lower()
    if not query:
        return {}
    for ev in espn_games:
        name = str(ev.get("name") or ev.get("shortName") or ev.get("title") or "").lower()
        if name and (query in name or name in query):
            state = str(
                ev.get("state")
                or ((ev.get("status") or {}).get("type") or {}).get("state")
                or ""
            ).lower()
            if state in {"post", "final", "completed"}:
                return {"status": "Final", "graded_at": utc_now_iso()}
    return {}


def evaluate_arb_snapshot_row(
    row_map: dict[str, Any],
    kalshi_lookup: dict[str, dict[str, Any]],
    poly_lookup: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Match Arb_Snapshots split headers: Polymarket US Slug + Kalshi Ticker."""
    pm_slug = str(get_field(row_map, "pm_slug")).strip().lower()
    k_ticker = str(get_field(row_map, "kalshi_ticker")).strip().lower()
    if not pm_slug and not k_ticker:
        return {}

    pm_mkt = poly_lookup.get(pm_slug) if pm_slug else None
    k_mkt = kalshi_lookup.get(k_ticker) if k_ticker else None

    settled_states = {"settled", "finalized", "resolved", "closed"}
    pm_state = str((pm_mkt or {}).get("status") or (pm_mkt or {}).get("state") or "").lower()
    k_state = str((k_mkt or {}).get("status") or (k_mkt or {}).get("state") or "").lower()

    pm_done = pm_state in settled_states
    k_done = k_state in settled_states

    if pm_done or k_done:
        outcomes = []
        if pm_done:
            pm_out = str((pm_mkt or {}).get("result") or (pm_mkt or {}).get("outcome") or "").upper()
            outcomes.append(f"PM:{pm_out or 'CLOSED'}")
        if k_done:
            k_out = str((k_mkt or {}).get("result") or (k_mkt or {}).get("outcome") or "").upper()
            outcomes.append(f"K:{k_out or 'CLOSED'}")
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
) -> dict[str, Any]:
    """Match live Bet Ledger (B5:R5): Event / Matchup, Selection, Status=Win/Loss/Pending."""
    venue = str(get_field(row_map, "venue")).strip().lower()
    event_txt = str(get_field(row_map, "event_matchup")).strip()
    selection_txt = str(get_field(row_map, "selection")).strip()
    if not event_txt and not selection_txt:
        return {}

    # Check direct ticker/slug match if a ticker appears in Event / Matchup or Selection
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
                return {"status": mapped, "result": outcome.upper(), "graded_at": utc_now_iso()}

    # Non-destructive status visibility check for ESPN-tracked matchups (never guesses prop hits)
    query = event_txt.lower()
    for ev in espn_games:
        name = str(ev.get("name") or ev.get("shortName") or ev.get("title") or "").lower()
        if query and name and (query in name or name in query):
            state = str(
                ev.get("state")
                or ((ev.get("status") or {}).get("type") or {}).get("state")
                or ""
            ).lower()
            if state in {"post", "final", "completed"}:
                # Leave Win/Loss to box-score verification; stamp optional Graded At if column exists
                return {"graded_at": utc_now_iso()}
    return {}


def build_sheet_updates(
    tab_name: str,
    all_values: list[list[Any]],
    snapshot: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compute surgical A1 cell updates using auto-detected header row & exact live aliases."""
    header_idx, norm_headers = detect_header_row(all_values, tab_name)
    data_rows = all_values[header_idx + 1 :]
    col_map = {h: idx + 1 for idx, h in enumerate(norm_headers) if h}

    crypto_prices = extract_crypto_prices(snapshot)
    kalshi_lookup = extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))
    poly_lookup = extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))
    espn_games = extract_espn_games(snapshot.get("espn") or {})

    batch_cells: list[dict[str, Any]] = []
    stats = {
        "header_row_1based": header_idx + 1,
        "columns_detected": len([h for h in norm_headers if h]),
        "has_status_col": resolve_col(col_map, "status") is not None,
        "has_result_col": resolve_col(col_map, "result") is not None,
        "has_graded_at_col": resolve_col(col_map, "graded_at") is not None,
        "rows_scanned": len(data_rows),
        "open_rows": 0,
        "skipped_parlays": 0,
        "rows_updated": 0,
        "cell_updates": 0,
    }

    for offset, row in enumerate(data_rows):
        if not any(str(c).strip() for c in row):
            continue
        sheet_row_num = header_idx + 2 + offset  # 1-based row number in Google Sheets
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
            updates = evaluate_bet_ledger_row(row_map, kalshi_lookup, poly_lookup, espn_games)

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


def post_webhook(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
        st, data, err = fetch_json(client, "POST", url, json_body=payload, retries=1)
        return {"status": st, "error": err, "response_preview": str(data)[:200]}


def summarize_endpoint_counts(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "health_status": (snapshot.get("health") or {}).get("status"),
        "crypto_symbols_live": sorted(extract_crypto_prices(snapshot).keys()),
        "espn_games_seen": len(extract_espn_games(snapshot.get("espn") or {})),
        "kalshi_markets_seen": len(
            extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))
        ),
        "polymarket_markets_seen": len(
            extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))
        ),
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
    dry_run = os.getenv("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}

    snapshot = poll_proxy(proxy_base_url)
    summary: dict[str, Any] = {
        "version": "v2",
        "run_at": utc_now_iso(),
        "guardrails": guardrails,
        "proxy_summary": summarize_endpoint_counts(snapshot),
        "sheets_sync": None,
        "alert_delivery": None,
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
        summary["sheets_sync"] = {
            "mode": "webhook",
            "result": post_webhook(
                sheet_webhook_url,
                {
                    "type": "hourly_auto_grade",
                    "execution_mode": "paper",
                    "timestamp": summary["run_at"],
                    "proxy_summary": summary["proxy_summary"],
                    "tabs": list(TARGET_TABS),
                },
            ),
        }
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

    total_updated = sum(
        int(tab_info.get("rows_updated") or 0)
        for tab_info in ((summary.get("sheets_sync") or {}).get("tabs") or {}).values()
        if isinstance(tab_info, dict)
    )
    if alert_webhook_url and not dry_run and (total_updated > 0 or snapshot.get("errors")):
        msg = (
            f"FlatLine Hourly Grader v2 ({summary['run_at']}): "
            f"{total_updated} row(s) updated; {len(snapshot.get('errors', []))} endpoint error(s)."
        )
        summary["alert_delivery"] = post_webhook(
            alert_webhook_url, {"content": msg, "text": msg, "summary": summary["proxy_summary"]}
        )

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
