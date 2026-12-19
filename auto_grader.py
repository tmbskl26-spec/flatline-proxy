#!/usr/bin/env python3
"""FlatLine Hourly Auto-Grader (paper mode, zero paid services).

Polls the live flatline-proxy endpoints, checks pending/open rows across
Bet Ledger, SalePoints_Crypto, SalePoints_GameDips, and Arb_Snapshots,
and updates only settled rows in Google Sheets (via Service Account API)
without touching unrelated rows or formulas.

Safety guardrails:
  - Strictly paper mode (EXECUTION_MODE=paper).
  - Strictly Polymarket US (gateway.polymarket.us) and Kalshi v2.
  - No parlays / combos / SGPs allowed.
  - Zero hardcoded API keys or secrets.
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
USER_AGENT = "FlatLine-AutoGrader/1.0 (paper-mode; GitHub-Actions)"

OPEN_STATUSES = {"open", "pending", "live", "ungraded", "active", ""}
PARLAY_PATTERN = re.compile(r"\b(parlay|combo|sgp|multi[- ]?leg|same[- ]?game)\b", re.I)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    cleaned = re.sub(r"[$,%\s,]", "", str(value))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def col_idx_to_a1(index_1based: int) -> str:
    """Convert 1-based column index to A1 column letters (1 -> A, 27 -> AA)."""
    letters = []
    n = index_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def is_parlay_row(row_map: dict[str, Any]) -> bool:
    for key in ("market", "bet_type", "type", "pick", "selection", "notes", "leg", "ticker"):
        if key in row_map and PARLAY_PATTERN.search(str(row_map[key])):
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
            if method == "GET":
                resp = client.get(url)
            else:
                resp = client.post(url, json=json_body or {})
            content_type = resp.headers.get("content-type", "")
            payload: Any = None
            if "json" in content_type.lower():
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
        timeout=20.0,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    ) as client:
        # 1. /health (also wakes Azure Container Apps from minReplicas=0)
        status, data, err = fetch_json(client, "GET", f"{base}/health", retries=3)
        results["health"] = {"status": status, "data": data, "error": err}
        if err or status != 200:
            results["errors"].append(f"/health status={status} err={err}")

        # 2. /crypto/spot
        status, data, err = fetch_json(client, "GET", f"{base}/crypto/spot")
        results["crypto_spot"] = {"status": status, "data": data, "error": err}
        if err or status != 200:
            results["errors"].append(f"/crypto/spot status={status} err={err}")

        # 3. /espn/{sport}
        for sport in SPORTS:
            status, data, err = fetch_json(client, "GET", f"{base}/espn/{sport}")
            results["espn"][sport] = {"status": status, "data": data, "error": err}
            if err:
                results["errors"].append(f"/espn/{sport} err={err}")

        # 4. /kalshi/markets (Kalshi v2)
        status, data, err = fetch_json(client, "GET", f"{base}/kalshi/markets")
        results["kalshi_markets"] = {"status": status, "data": data, "error": err}
        if err or status != 200:
            results["errors"].append(f"/kalshi/markets status={status} err={err}")

        # 5. /polymarket/markets (Polymarket US)
        status, data, err = fetch_json(client, "GET", f"{base}/polymarket/markets")
        results["polymarket_markets"] = {"status": status, "data": data, "error": err}
        if err or status != 200:
            results["errors"].append(f"/polymarket/markets status={status} err={err}")

        # 6. POST /alerts/check (optional route)
        status, data, err = fetch_json(
            client,
            "POST",
            f"{base}/alerts/check",
            json_body={"source": "github_actions_hourly", "execution_mode": "paper"},
            retries=1,
        )
        results["alerts_check"] = {"status": status, "data": data, "error": err}

    return results


def extract_crypto_prices(snapshot: dict[str, Any]) -> dict[str, float]:
    """Normalize common crypto spot JSON shapes into {SYMBOL: float_price}."""
    prices: dict[str, float] = {}
    data = (snapshot.get("crypto_spot") or {}).get("data")
    if isinstance(data, dict):
        # e.g. {"BTC": 95000, "ETH": 3400} or {"prices": {"BTC": {"price": ...}}}
        container = data.get("prices_usd") if isinstance(data.get("prices_usd"), dict) else (data.get("prices") if isinstance(data.get("prices"), dict) else data)
        if isinstance(container, dict):
            for k, v in container.items():
                sym = str(k).upper().replace("-USD", "").replace("USDT", "")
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
    """Index Kalshi / Polymarket US markets by ticker or slug."""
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
    """Check if a SalePoints_Crypto open row reached its target/stop price."""
    sym_raw = str(
        row_map.get("asset") or row_map.get("symbol") or row_map.get("coin") or ""
    ).upper()
    sym = sym_raw.replace("-USD", "").replace("USDT", "").strip()
    spot = crypto_prices.get(sym)
    if spot is None:
        return {}
    target = safe_float(
        row_map.get("target_price")
        or row_map.get("sale_point")
        or row_map.get("target")
    )
    stop = safe_float(row_map.get("stop_price") or row_map.get("stop"))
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


def evaluate_market_row(
    row_map: dict[str, Any],
    kalshi_lookup: dict[str, dict[str, Any]],
    poly_lookup: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Check if a Bet Ledger or Arb_Snapshots row matches a settled market."""
    venue = str(row_map.get("venue") or row_map.get("exchange") or "").strip().lower()
    ticker = str(
        row_map.get("ticker")
        or row_map.get("market_ticker")
        or row_map.get("slug")
        or row_map.get("market_id")
        or ""
    ).strip().lower()
    if not ticker:
        return {}

    market: dict[str, Any] | None = None
    if "kalshi" in venue:
        market = kalshi_lookup.get(ticker)
    elif "poly" in venue:
        market = poly_lookup.get(ticker)
    else:
        market = kalshi_lookup.get(ticker) or poly_lookup.get(ticker)

    if not market:
        return {}

    raw_status = str(market.get("status") or market.get("state") or "").strip().lower()
    if raw_status not in {"settled", "finalized", "resolved", "closed"}:
        return {}

    outcome = str(
        market.get("result") or market.get("outcome") or market.get("winner") or ""
    ).strip()
    if not outcome:
        return {}

    updates: dict[str, Any] = {
        "status": "Settled",
        "result": outcome.upper(),
        "graded_at": utc_now_iso(),
    }
    return updates


def evaluate_gamedip_row(
    row_map: dict[str, Any], espn_games: list[dict[str, Any]]
) -> dict[str, Any]:
    """Check SalePoints_GameDips open rows against ESPN final status."""
    query = str(
        row_map.get("game") or row_map.get("matchup") or row_map.get("event") or ""
    ).strip().lower()
    if not query:
        return {}

    for ev in espn_games:
        name = str(ev.get("name") or ev.get("shortName") or ev.get("title") or "").lower()
        if query and name and (query in name or name in query):
            state = str(
                ev.get("state")
                or ((ev.get("status") or {}).get("type") or {}).get("state")
                or ""
            ).lower()
            if state in {"post", "final", "completed"}:
                return {"status": "Final", "graded_at": utc_now_iso()}
    return {}


def build_sheet_updates(
    tab_name: str,
    header_row: list[str],
    data_rows: list[list[Any]],
    snapshot: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compute surgical A1 cell updates without touching unrelated rows or formulas."""
    norm_headers = [normalize_header(h) for h in header_row]
    col_map = {h: idx + 1 for idx, h in enumerate(norm_headers) if h}

    crypto_prices = extract_crypto_prices(snapshot)
    kalshi_lookup = extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))
    poly_lookup = extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))
    espn_games = extract_espn_games(snapshot.get("espn") or {})

    batch_cells: list[dict[str, Any]] = []
    stats = {
        "rows_scanned": len(data_rows),
        "open_rows": 0,
        "skipped_parlays": 0,
        "rows_updated": 0,
        "cell_updates": 0,
    }

    for offset, row in enumerate(data_rows):
        sheet_row_num = offset + 2  # Row 1 is header
        row_map = {
            norm_headers[i]: (row[i] if i < len(row) else "")
            for i in range(len(norm_headers))
            if norm_headers[i]
        }
        status_val = str(row_map.get("status") or "").strip().lower()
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
        else:
            updates = evaluate_market_row(row_map, kalshi_lookup, poly_lookup)

        if not updates:
            continue

        row_changed = False
        for field_key, new_val in updates.items():
            # Match flexible header aliases without overwriting unrelated columns
            if field_key in col_map:
                col_idx = col_map[field_key]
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
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds = Credentials.from_service_account_info(creds_info, scopes=scopes)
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
        header_row = all_values[0]
        data_rows = all_values[1:]
        cell_updates, stats = build_sheet_updates(tab_name, header_row, data_rows, snapshot)
        if cell_updates and not dry_run:
            ws.batch_update(cell_updates, value_input_option="USER_ENTERED")
        tab_reports[tab_name] = {"present": True, "dry_run": dry_run, **stats}

    return {"mode": "service_account", "gsheet_id": gsheet_id, "tabs": tab_reports}


def post_webhook(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
        status, data, err = fetch_json(client, "POST", url, json_body=payload, retries=1)
        return {"status": status, "error": err, "response_preview": str(data)[:200]}


def summarize_endpoint_counts(snapshot: dict[str, Any]) -> dict[str, Any]:
    kalshi_n = len(
        extract_market_lookup((snapshot.get("kalshi_markets") or {}).get("data"))
    )
    poly_n = len(
        extract_market_lookup((snapshot.get("polymarket_markets") or {}).get("data"))
    )
    crypto_prices = extract_crypto_prices(snapshot)
    espn_games_n = len(extract_espn_games(snapshot.get("espn") or {}))
    return {
        "health_status": (snapshot.get("health") or {}).get("status"),
        "crypto_symbols_live": sorted(crypto_prices.keys()),
        "espn_games_seen": espn_games_n,
        "kalshi_markets_seen": kalshi_n,
        "polymarket_markets_seen": poly_n,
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
                    "action": "hourly_auto_grade",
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

    # Optional alert webhook notification
    total_updated = 0
    tabs = (summary.get("sheets_sync") or {}).get("tabs") or {}
    for tab_info in tabs.values():
        if isinstance(tab_info, dict):
            total_updated += int(tab_info.get("rows_updated") or 0)

    if alert_webhook_url and not dry_run and (total_updated > 0 or snapshot.get("errors")):
        msg = (
            f"FlatLine Hourly Grader ({summary['run_at']}): "
            f"{total_updated} row(s) updated across Sheet tabs; "
            f"{len(snapshot.get('errors', []))} endpoint error(s)."
        )
        summary["alert_delivery"] = post_webhook(
            alert_webhook_url, {"content": msg, "text": msg, "summary": summary["proxy_summary"]}
        )

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
