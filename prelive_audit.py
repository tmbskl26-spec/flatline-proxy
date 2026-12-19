#!/usr/bin/env python3
"""FlatLine Pro Pre-Live Readiness Audit (Dec 25-26, 2026 micro-live target).

Standalone $0 script (stdlib + httpx; optional gspread/google-auth only when
GOOGLE_SERVICE_ACCOUNT_JSON is configured).

Checks:
  1. Live Azure proxy endpoints:
     - GET /health
     - GET /arbs (errors == {}, scanned.matched_pairs > 0, zero parlays/combos/KXMVECROSSCATEGORY)
     - GET /catalysts?query=NVIDIA+Anthropic
     - GET /crypto/spot
     - GET /espn/injuries/nba
  2. Optional Go / No-Go Scorecard from Google Sheets (GOOGLE_SERVICE_ACCOUNT_JSON)
     or a local CSV export (--csv /path/to/bet_ledger.csv).
     Handles both Row 1 headers and the live EdgeForce Bet Ledger layout (Row 5, B5:R5).

Never hardcodes API keys or secrets. Does not modify Azure, GitHub, or Sheets.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

DEFAULT_PROXY_BASE_URL = (
    "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io"
)
DEFAULT_GSHEET_ID = "1ucTNnGoLF1Hq9AjUv3NVwdviM7EbXjZiqccblLRBrwQ"
USER_AGENT = "FlatLine-PreLiveAudit/1.0 (read-only; paper-mode)"

BANNED_PATTERN = re.compile(
    r"(kxmvecrosscategory|\bparlay\b|\bcombo\b|\bsgp\b|multi[- ]?leg|same[- ]?game\s+parlay)",
    re.I,
)
FEE_IN_NOTES_RE = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)\s*(?:kalshi\s+)?fee", re.I)

SETTLED_WIN = {"win", "won", "w"}
SETTLED_LOSS = {"loss", "lost", "l"}
SETTLED_PUSH = {"push", "void", "cancelled", "canceled"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_header(val: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(val or "").strip().lower()).strip("_")


def parse_number(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    # Strip currency, commas, percent, escaped markdown signs
    s = s.replace("\\+", "+").replace("\\-", "-").replace("$", "").replace(",", "").replace("%", "")
    s = s.strip()
    try:
        return float(s)
    except ValueError:
        return None


def fetch_endpoint(client: httpx.Client, url: str) -> tuple[int, Any, str | None]:
    try:
        resp = client.get(url)
        ctype = resp.headers.get("content-type", "")
        if "json" in ctype.lower():
            return resp.status_code, resp.json(), None
        return resp.status_code, resp.text[:500], None
    except Exception as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"


def audit_proxy(base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    checks: dict[str, Any] = {}
    blockers: list[str] = []

    with httpx.Client(
        timeout=30.0,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    ) as client:
        # 1. /health
        st, data, err = fetch_endpoint(client, f"{base}/health")
        health_ok = st == 200 and isinstance(data, dict) and data.get("status") == "ok"
        checks["health"] = {
            "status_code": st,
            "ok": health_ok,
            "execution_mode": data.get("execution_mode") if isinstance(data, dict) else None,
            "kalshi_use_demo": data.get("kalshi_use_demo") if isinstance(data, dict) else None,
            "error": err,
        }
        if not health_ok:
            blockers.append(f"/health failed (status={st}, err={err})")

        # 2. /arbs
        st, data, err = fetch_endpoint(client, f"{base}/arbs")
        errors_obj = data.get("errors") if isinstance(data, dict) else None
        scanned = data.get("scanned") if isinstance(data, dict) and isinstance(data.get("scanned"), dict) else {}
        matched_pairs = int(scanned.get("matched_pairs") or 0)
        arbs_list = data.get("arbs") if isinstance(data, dict) and isinstance(data.get("arbs"), list) else []

        banned_hits: list[str] = []
        arb_fees: list[float] = []
        arb_slippages_cents: list[float] = []
        for arb in arbs_list:
            if not isinstance(arb, dict):
                continue
            blob = " ".join(
                str(arb.get(k) or "")
                for k in ("event_title", "kalshi_title", "polymarket_slug", "kalshi_ticker", "market_kind")
            )
            m = BANNED_PATTERN.search(blob)
            if m:
                banned_hits.append(f"{arb.get('kalshi_ticker') or arb.get('polymarket_slug')}: {m.group(0)}")
            fee = parse_number(arb.get("total_fees_usd"))
            if fee is not None:
                arb_fees.append(fee)
            legs = arb.get("legs") or {}
            if isinstance(legs, dict):
                for leg in legs.values():
                    if isinstance(leg, dict):
                        slip = parse_number(leg.get("slippage_cents"))
                        if slip is not None:
                            arb_slippages_cents.append(slip)

        arbs_errors_empty = isinstance(errors_obj, dict) and len(errors_obj) == 0
        arbs_ok = st == 200 and arbs_errors_empty and matched_pairs > 0 and len(banned_hits) == 0
        checks["arbs"] = {
            "status_code": st,
            "ok": arbs_ok,
            "errors": errors_obj,
            "errors_empty": arbs_errors_empty,
            "scanned": scanned,
            "matched_pairs": matched_pairs,
            "arb_count": len(arbs_list),
            "banned_parlay_or_combo_hits": banned_hits,
            "avg_total_fee_usd": round(sum(arb_fees) / len(arb_fees), 4) if arb_fees else 0.0,
            "avg_leg_slippage_cents": (
                round(sum(arb_slippages_cents) / len(arb_slippages_cents), 3)
                if arb_slippages_cents
                else 0.0
            ),
            "compliance": data.get("compliance") if isinstance(data, dict) else None,
            "error": err,
        }
        if not arbs_errors_empty:
            blockers.append(f"/arbs returned non-empty errors: {errors_obj}")
        if matched_pairs <= 0:
            blockers.append("/arbs returned matched_pairs == 0")
        if banned_hits:
            blockers.append(f"/arbs leaked banned parlays/combos: {banned_hits}")

        # 3. /catalysts?query=NVIDIA+Anthropic
        st, data, err = fetch_endpoint(client, f"{base}/catalysts?query=NVIDIA+Anthropic")
        cat_count = int(data.get("count") or 0) if isinstance(data, dict) else 0
        cat_ok = st == 200 and cat_count > 0
        checks["catalysts"] = {
            "status_code": st,
            "ok": cat_ok,
            "query": "NVIDIA Anthropic",
            "headline_count": cat_count,
            "cached": data.get("cached") if isinstance(data, dict) else None,
            "error": err,
        }
        if not cat_ok:
            blockers.append(f"/catalysts check failed (status={st}, count={cat_count}, err={err})")

        # 4. /crypto/spot
        st, data, err = fetch_endpoint(client, f"{base}/crypto/spot")
        prices_usd = data.get("prices_usd") if isinstance(data, dict) and isinstance(data.get("prices_usd"), dict) else {}
        crypto_ok = st == 200 and len(prices_usd) > 0
        checks["crypto_spot"] = {
            "status_code": st,
            "ok": crypto_ok,
            "source": data.get("source") if isinstance(data, dict) else None,
            "symbols_count": len(prices_usd),
            "symbols": sorted(prices_usd.keys()),
            "error": err,
        }
        if not crypto_ok:
            blockers.append(f"/crypto/spot failed (status={st}, symbols={len(prices_usd)}, err={err})")

        # 5. /espn/injuries/nba
        st, data, err = fetch_endpoint(client, f"{base}/espn/injuries/nba")
        total_inj = int(data.get("total_injuries") or 0) if isinstance(data, dict) else 0
        kill_cnt = int(data.get("kill_switch_count") or 0) if isinstance(data, dict) else 0
        inj_ok = st == 200 and isinstance(data, dict) and "total_injuries" in data
        checks["espn_injuries_nba"] = {
            "status_code": st,
            "ok": inj_ok,
            "total_injuries": total_inj,
            "kill_switch_count": kill_cnt,
            "overall_flag": data.get("overall_flag") if isinstance(data, dict) else None,
            "error": err,
        }
        if not inj_ok:
            blockers.append(f"/espn/injuries/nba failed (status={st}, err={err})")

    return {"base_url": base, "all_ok": len(blockers) == 0, "blockers": blockers, "checks": checks}


def extract_ledger_rows(raw_rows: list[list[str]]) -> list[dict[str, str]]:
    """Detect header row automatically (Row 1 or Row 5 B5:R5 layout)."""
    header_idx: int | None = None
    for idx, row in enumerate(raw_rows[:15]):
        norm = [normalize_header(c) for c in row]
        if "status" in norm and (
            "stake" in norm or "stake_usd" in norm or any(h.startswith("stake") for h in norm)
        ):
            header_idx = idx
            break
    if header_idx is None:
        return []

    headers = [normalize_header(c) for c in raw_rows[header_idx]]
    records: list[dict[str, str]] = []
    for row in raw_rows[header_idx + 1 :]:
        if not any(str(c).strip() for c in row):
            continue
        rec: dict[str, str] = {}
        for col_i, h in enumerate(headers):
            if h:
                rec[h] = row[col_i].strip() if col_i < len(row) else ""
        records.append(rec)
    return records


def load_rows_from_csv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.reader(fh))


def load_rows_from_gsheet(gsheet_id: str, sa_json: str, tab_name: str = "Bet Ledger") -> list[list[str]]:
    import gspread
    from google.oauth2.service_account import Credentials

    creds_info = json.loads(sa_json)
    creds = Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )
    gc = gspread.authorize(creds)
    ws = gc.open_by_key(gsheet_id).worksheet(tab_name)
    return ws.get_all_values()


def first_value(rec: dict[str, str], keys: tuple[str, ...]) -> str:
    for k in keys:
        if k in rec and rec[k] != "":
            return rec[k]
    return ""


def compute_scorecard(
    records: list[dict[str, str]],
    *,
    target_min: int,
    target_max: int,
    daily_loss_stop: float,
    max_stake_cap_pct: float,
    bankroll: float,
) -> dict[str, Any]:
    settled_wins = 0
    settled_losses = 0
    settled_pushes = 0
    pending_count = 0
    parlay_violations = 0

    total_staked = 0.0
    total_pnl = 0.0
    clv_values: list[float] = []
    fee_values: list[float] = []
    slippage_notes = 0

    # Track cumulative P/L curve for max drawdown
    cum_pnl = 0.0
    peak_pnl = 0.0
    max_drawdown = 0.0
    max_single_stake = 0.0

    for rec in records:
        blob = " ".join(rec.values())
        if BANNED_PATTERN.search(blob):
            parlay_violations += 1

        status_raw = first_value(rec, ("status", "result")).lower()
        stake = parse_number(first_value(rec, ("stake", "stake_usd"))) or 0.0
        pnl = parse_number(first_value(rec, ("net_p_l", "net_p_l_usd", "net_pnl", "net_pnl_usd", "pnl")))
        clv = parse_number(first_value(rec, ("clv", "clv_pct")))
        fee = parse_number(first_value(rec, ("fees", "fees_usd", "fee")))
        notes = first_value(rec, ("notes", "source_notes"))

        if stake > max_single_stake:
            max_single_stake = stake
        if fee is not None:
            fee_values.append(fee)
        elif notes:
            m = FEE_IN_NOTES_RE.search(notes)
            if m:
                fee_values.append(float(m.group(1)))
        if notes and "slippage" in notes.lower():
            slippage_notes += 1

        is_win = status_raw in SETTLED_WIN
        is_loss = status_raw in SETTLED_LOSS
        is_push = status_raw in SETTLED_PUSH

        if is_win or is_loss or is_push:
            if is_win:
                settled_wins += 1
            elif is_loss:
                settled_losses += 1
            else:
                settled_pushes += 1
            total_staked += stake
            if pnl is not None:
                total_pnl += pnl
                cum_pnl += pnl
                if cum_pnl > peak_pnl:
                    peak_pnl = cum_pnl
                dd = peak_pnl - cum_pnl
                if dd > max_drawdown:
                    max_drawdown = dd
            if clv is not None:
                clv_values.append(clv)
        elif status_raw in {"pending", "open", "live", ""}:
            pending_count += 1

    settled_total = settled_wins + settled_losses + settled_pushes
    decided = settled_wins + settled_losses
    win_rate_pct = (settled_wins / decided * 100.0) if decided > 0 else 0.0
    roi_pct = (total_pnl / total_staked * 100.0) if total_staked > 0 else 0.0
    avg_clv_pct = (sum(clv_values) / len(clv_values)) if clv_values else None
    max_stake_cap_usd = round(bankroll * (max_stake_cap_pct / 100.0), 2)

    gates = {
        "settled_trades_vs_target": {
            "actual": settled_total,
            "target_range": f"{target_min}-{target_max}",
            "pass": settled_total >= target_min,
        },
        "win_rate_pct": round(win_rate_pct, 2),
        "roi_pct": round(roi_pct, 2),
        "avg_clv_pct": round(avg_clv_pct, 2) if avg_clv_pct is not None else None,
        "clv_positive": (avg_clv_pct > 0) if avg_clv_pct is not None else None,
        "max_drawdown_vs_daily_loss_stop": {
            "max_drawdown_usd": round(max_drawdown, 2),
            "daily_loss_stop_usd": round(daily_loss_stop, 2),
            "pass": max_drawdown <= daily_loss_stop,
        },
        "zero_parlays": {"violations": parlay_violations, "pass": parlay_violations == 0},
        "stake_cap_reference": {
            "bankroll_usd": bankroll,
            "max_stake_cap_pct": max_stake_cap_pct,
            "max_stake_cap_usd": max_stake_cap_usd,
            "max_observed_stake_usd": round(max_single_stake, 2),
            "note": "Micro-live target: $5-$10 sizing, 0.25x Kelly, 5% max stake cap.",
        },
    }

    return {
        "rows_parsed": len(records),
        "settled_trades": settled_total,
        "wins": settled_wins,
        "losses": settled_losses,
        "pushes": settled_pushes,
        "pending_trades": pending_count,
        "total_staked_usd": round(total_staked, 2),
        "net_pnl_usd": round(total_pnl, 2),
        "fee_summary": {
            "tracked_fees_usd": round(sum(fee_values), 2),
            "rows_with_fee_data": len(fee_values),
            "rows_mentioning_slippage": slippage_notes,
        },
        "gates": gates,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="FlatLine Pro pre-live readiness audit.")
    parser.add_argument(
        "--proxy-url",
        default=os.getenv("PROXY_BASE_URL", DEFAULT_PROXY_BASE_URL),
        help="Base URL for flatline-proxy on Azure Container Apps.",
    )
    parser.add_argument(
        "--gsheet-id",
        default=os.getenv("GSHEET_ID", DEFAULT_GSHEET_ID),
        help="Google Sheet ID for EdgeForce Betting & Arb Ledger.",
    )
    parser.add_argument(
        "--csv",
        dest="csv_path",
        default="",
        help="Optional local CSV export path of Bet Ledger.",
    )
    parser.add_argument("--target-min", type=int, default=20, help="Min settled trades target.")
    parser.add_argument("--target-max", type=int, default=30, help="Max settled trades target.")
    parser.add_argument(
        "--daily-loss-stop",
        type=float,
        default=25.0,
        help="Daily loss stop in USD (default: $25).",
    )
    parser.add_argument("--bankroll", type=float, default=1000.0, help="Reference bankroll USD.")
    parser.add_argument("--max-stake-cap-pct", type=float, default=5.0, help="Max stake cap %.")
    args = parser.parse_args()

    proxy_audit = audit_proxy(args.proxy_url)

    sa_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    ledger_source = "proxy_only"
    scorecard: dict[str, Any] | None = None
    ledger_error: str | None = None

    try:
        if args.csv_path:
            ledger_source = f"csv:{args.csv_path}"
            raw_rows = load_rows_from_csv(Path(args.csv_path))
            records = extract_ledger_rows(raw_rows)
            scorecard = compute_scorecard(
                records,
                target_min=args.target_min,
                target_max=args.target_max,
                daily_loss_stop=args.daily_loss_stop,
                max_stake_cap_pct=args.max_stake_cap_pct,
                bankroll=args.bankroll,
            )
        elif sa_json:
            ledger_source = f"gsheet:{args.gsheet_id}"
            raw_rows = load_rows_from_gsheet(args.gsheet_id, sa_json, "Bet Ledger")
            records = extract_ledger_rows(raw_rows)
            scorecard = compute_scorecard(
                records,
                target_min=args.target_min,
                target_max=args.target_max,
                daily_loss_stop=args.daily_loss_stop,
                max_stake_cap_pct=args.max_stake_cap_pct,
                bankroll=args.bankroll,
            )
    except Exception as exc:
        ledger_error = f"{type(exc).__name__}: {exc}"

    if not proxy_audit["all_ok"]:
        verdict = "NO-GO"
    elif scorecard is None:
        verdict = "PROXY-READY (LEDGER PENDING)"
    else:
        g = scorecard["gates"]
        all_gates_pass = (
            g["settled_trades_vs_target"]["pass"]
            and g["max_drawdown_vs_daily_loss_stop"]["pass"]
            and g["zero_parlays"]["pass"]
            and (g["clv_positive"] is not False)
        )
        verdict = "GO (MICRO-LIVE READY)" if all_gates_pass else "HOLD (CONTINUE PAPER)"

    report = {
        "audit_at": utc_now_iso(),
        "micro_live_target": "2026-12-25 to 2026-12-26 ($5-$10 sizing, 0.25x Kelly, 5% cap, no parlays)",
        "verdict": verdict,
        "ledger_source": ledger_source,
        "ledger_error": ledger_error,
        "proxy_audit": proxy_audit,
        "scorecard": scorecard,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
