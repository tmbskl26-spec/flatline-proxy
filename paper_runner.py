#!/usr/bin/env python3
"""FlatLine Pro Automated Paper Runner & Go/No-Go Gate Evaluator.

Standalone script (stdlib + httpx) designed for scheduled execution (e.g.
GitHub Actions cron every 15 minutes) to continuously build statistically
meaningful paper-trading data WITHOUT risking real capital.

Strict safety guarantees:
  - Refuses to run unless EXECUTION_MODE=paper.
  - Never touches trading credentials or submits real orders.
  - Defaults to $0 maker-fee series (crypto binaries + NCAAW) on the MM desk
    and uses strict trade-through + queue-haircut fill simulation.
  - Evaluates a hard quantitative Go/No-Go gate before flagging readiness for
    manual micro-live review (never auto-enables live trading).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

DEFAULT_PROXY_BASE_URL = "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io"
DEFAULT_ZERO_MAKER_SERIES = "KXBTCD,KXETHD,KXSOLD,KXXRPD,KXDOGED,KXBNBD,KXNCAAWBGAME"
DEFAULT_FALLBACK_SERIES = "KXNHLGAME,KXNBAGAME,KXNFLGAME"
USER_AGENT = "FlatLine-PaperRunner/1.1 (paper-mode-only)"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def evaluate_go_no_go(
    mm_summary: dict[str, Any],
    ops_status: dict[str, Any],
    *,
    calibration: dict[str, Any] | None = None,
    min_round_trips: int = 100,
    min_net_pnl_usd: float = 0.0,
    min_avg_adverse_drift_cents: float = -1.0,
    min_settled_cal: int = 50,
    max_ece: float = 0.10,
) -> dict[str, Any]:
    """Evaluate quantitative readiness gate before any human-approved micro-live test."""
    paired = float(mm_summary.get("paired_round_trips") or 0.0)
    net_pnl = float(mm_summary.get("net_pnl_usd") or 0.0)
    avg_drift = float(mm_summary.get("avg_adverse_drift_cents") or 0.0)
    total_fills = int(mm_summary.get("total_fills") or 0)
    rebate_days = ops_status.get("pm_us_rebate_days_left")
    rebate_active = bool(ops_status.get("pm_us_rebate_active"))

    checks: dict[str, Any] = {
        "min_round_trips": {
            "passed": paired >= min_round_trips,
            "actual": paired,
            "required": min_round_trips,
        },
        "positive_net_pnl_after_fees": {
            "passed": net_pnl > min_net_pnl_usd,
            "actual": net_pnl,
            "required_gt": min_net_pnl_usd,
        },
        "bounded_adverse_selection": {
            "passed": (total_fills > 0) and (avg_drift >= min_avg_adverse_drift_cents),
            "actual": avg_drift,
            "required_gte": min_avg_adverse_drift_cents,
        },
        "durable_state_backend": {
            "passed": not bool(ops_status.get("mm_state_ephemeral_tmp", True)),
            "backend": ops_status.get("mm_state_backend"),
        },
    }

    if calibration is not None:
        n_cal = int(calibration.get("n_settled") or 0)
        skill = calibration.get("brier_skill_vs_market")
        ece = calibration.get("ece")
        checks["brier_skill_calibration"] = {
            "passed": (n_cal >= min_settled_cal) and (skill is not None and float(skill) > 0.0) and (ece is not None and float(ece) <= max_ece),
            "n_settled": n_cal,
            "required_settled": min_settled_cal,
            "brier_skill_vs_market": skill,
            "ece": ece,
            "max_ece": max_ece,
        }

    warnings: list[str] = []
    if rebate_active and rebate_days is not None and float(rebate_days) <= 14.0:
        warnings.append(
            f"PM_US_REBATE_EXPIRY_WARNING: PMXN-2026-6 70% taker rebate expires in {rebate_days} days "
            "(2027-01-01T00:00:00Z). Shift taker arbs to maker-only or re-verify net edge."
        )
    elif not rebate_active:
        warnings.append(
            "PM_US_REBATE_EXPIRED: Full Polymarket US taker fee (0.0695 * C * p * (1-p)) is in effect."
        )

    all_passed = all(bool(c.get("passed")) for c in checks.values())
    return {
        "status": "READY_FOR_MICRO_LIVE_REVIEW" if all_passed else "HOLD_PAPER",
        "auto_live_enabled": False,
        "checks": checks,
        "warnings": warnings,
    }


async def _fetch_json(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    try:
        resp = await client.request(method, url, **kwargs)
        if resp.status_code != 200:
            return {"_ok": False, "_status": resp.status_code, "_error": resp.text[:240]}
        data = resp.json()
        if isinstance(data, dict):
            return {"_ok": True, **data}
        return {"_ok": True, "data": data}
    except Exception as exc:
        return {"_ok": False, "_status": 0, "_error": f"{type(exc).__name__}: {exc}"}


def _summarize_scanner_snapshot(
    arbs: dict[str, Any],
    ladder: dict[str, Any],
    crypto_ev: dict[str, Any],
    longshot: dict[str, Any],
    crypto_radar: dict[str, Any],
    soccer_3way: dict[str, Any] | None = None,
) -> dict[str, Any]:
    arb_list = arbs.get("arbs") if isinstance(arbs.get("arbs"), list) else []
    ladder_list = ladder.get("opportunities") if isinstance(ladder.get("opportunities"), list) else (
        ladder.get("arbs") if isinstance(ladder.get("arbs"), list) else []
    )
    ev_list = crypto_ev.get("opportunities") if isinstance(crypto_ev.get("opportunities"), list) else (
        crypto_ev.get("edges") if isinstance(crypto_ev.get("edges"), list) else []
    )
    fade_list = longshot.get("candidates") if isinstance(longshot.get("candidates"), list) else []
    radar_alerts = crypto_radar.get("signals") if isinstance(crypto_radar.get("signals"), list) else (
        crypto_radar.get("assets") if isinstance(crypto_radar.get("assets"), list) else []
    )
    s3 = soccer_3way or {}
    s3_opps = s3.get("opportunities") if isinstance(s3.get("opportunities"), list) else []
    return {
        "cross_venue_arbs_count": len(arb_list),
        "cross_venue_matched_pairs": (arbs.get("scanned") or {}).get("matched_pairs") if isinstance(arbs.get("scanned"), dict) else None,
        "ladder_arbs_count": len(ladder_list),
        "soccer_3way_count": len(s3_opps),
        "crypto_ev_count": len(ev_list),
        "zero_maker_longshot_fades": len([x for x in fade_list if not x.get("has_maker_fee")]),
        "crypto_radar_count": len(radar_alerts),
        "errors": {
            "arbs": arbs.get("_error") if not arbs.get("_ok") else None,
            "ladder": ladder.get("_error") if not ladder.get("_ok") else None,
            "soccer_3way": s3.get("_error") if (soccer_3way is not None and not s3.get("_ok")) else None,
            "crypto_ev": crypto_ev.get("_error") if not crypto_ev.get("_ok") else None,
            "longshot": longshot.get("_error") if not longshot.get("_ok") else None,
            "crypto_radar": crypto_radar.get("_error") if not crypto_radar.get("_ok") else None,
        },
        "top_arbs": arb_list[:3],
        "top_ladder": ladder_list[:3],
        "top_soccer_3way": s3_opps[:3],
        "top_crypto_ev": ev_list[:3],
    }


async def run_cycle() -> dict[str, Any]:
    execution_mode = os.getenv("EXECUTION_MODE", "paper").strip().lower()
    if execution_mode != "paper":
        raise RuntimeError(f"Refusing to run paper_runner: EXECUTION_MODE must be 'paper' (got '{execution_mode}').")

    base = os.getenv("PROXY_BASE_URL", DEFAULT_PROXY_BASE_URL).rstrip("/")
    series = os.getenv("MM_SERIES", DEFAULT_ZERO_MAKER_SERIES).strip() or DEFAULT_ZERO_MAKER_SERIES
    fallback_series = os.getenv("MM_FALLBACK_SERIES", DEFAULT_FALLBACK_SERIES).strip() or None
    min_spread = _env_float("MM_MIN_SPREAD", 2.0)
    fallback_min_spread = _env_float("MM_FALLBACK_MIN_SPREAD", 4.0)
    min_quotes = _env_int("MM_MIN_ACTIVE_QUOTES", 3)
    quote_size = _env_float("MM_QUOTE_SIZE", 5.0)
    max_inv = _env_float("MM_MAX_INVENTORY", 25.0)
    queue_haircut = _env_float("MM_QUEUE_HAIRCUT", 0.5)
    fill_model = os.getenv("MM_FILL_MODEL", "strict").strip().lower()
    if fill_model not in ("strict", "touch"):
        fill_model = "strict"
    dry_run = os.getenv("DRY_RUN", "false").strip().lower() == "true"

    timeout = httpx.Timeout(30.0, connect=8.0)
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}) as client:
        ops = await _fetch_json(client, "GET", f"{base}/ops/status")
        if not ops.get("_ok"):
            return {"ok": False, "timestamp_utc": _utc_iso(), "error": f"/ops/status failed: {ops}"}
        if str(ops.get("execution_mode", "paper")).lower() != "paper":
            raise RuntimeError(f"Proxy is not in paper mode (execution_mode={ops.get('execution_mode')}). Aborting.")

        mm_state_before = await _fetch_json(client, "GET", f"{base}/mm/paper/state")
        active_before = int(((mm_state_before.get("summary") or {}).get("active_quotes")) or 0)

        auto_quote_res: dict[str, Any] | None = None
        if not dry_run and active_before < min_quotes:
            auto_quote_res = await _fetch_json(
                client,
                "POST",
                f"{base}/mm/paper/auto-quote",
                json={
                    "series": series,
                    "top_n": min_quotes,
                    "size": quote_size,
                    "max_inventory": max_inv,
                    "min_spread": min_spread,
                    "fallback_series": fallback_series,
                    "fallback_min_spread": fallback_min_spread,
                },
            )

        tick_res: dict[str, Any] | None = None
        if not dry_run:
            tick_res = await _fetch_json(
                client,
                "POST",
                f"{base}/mm/paper/tick",
                params={"fill_model": fill_model, "queue_haircut": queue_haircut},
            )

        # Read-only opportunity scans run concurrently
        arbs, ladder, crypto_ev, longshot, crypto_radar, soccer_3way = await asyncio.gather(
            _fetch_json(client, "GET", f"{base}/arbs"),
            _fetch_json(client, "GET", f"{base}/scanner/ladder-arb"),
            _fetch_json(client, "GET", f"{base}/scanner/crypto-ev"),
            _fetch_json(client, "GET", f"{base}/scanner/longshot-fade", params={"series": series}),
            _fetch_json(client, "GET", f"{base}/crypto/radar"),
            _fetch_json(client, "GET", f"{base}/scanner/soccer-3way-arb"),
        )

        # Refresh MM state snapshot after tick (or reuse before-state in dry_run)
        mm_after = (tick_res or {}).get("desk") if (tick_res and tick_res.get("_ok")) else mm_state_before
        mm_summary = (mm_after or {}).get("summary") or {}

        gate = evaluate_go_no_go(
            mm_summary,
            ops,
            min_round_trips=_env_int("GATE_MIN_ROUND_TRIPS", 100),
            min_net_pnl_usd=_env_float("GATE_MIN_NET_PNL_USD", 0.0),
            min_avg_adverse_drift_cents=_env_float("GATE_MIN_AVG_ADVERSE_DRIFT_CENTS", -1.0),
        )

        report: dict[str, Any] = {
            "ok": True,
            "timestamp_utc": _utc_iso(),
            "epoch_ts": int(time.time()),
            "execution_mode": "paper",
            "dry_run": dry_run,
            "proxy_version": ops.get("version"),
            "mm_series": series,
            "fill_model": fill_model,
            "queue_haircut": queue_haircut,
            "mm": {
                "active_quotes_before": active_before,
                "auto_quoted_count": (auto_quote_res or {}).get("quoted_count", 0) if auto_quote_res else 0,
                "new_fills_count": (tick_res or {}).get("new_fills_count", 0) if tick_res else 0,
                "summary": mm_summary,
            },
            "scanners": _summarize_scanner_snapshot(arbs, ladder, crypto_ev, longshot, crypto_radar, soccer_3way),
            "go_no_go": gate,
        }

        # Persist local JSONL + latest snapshot
        log_path = Path(os.getenv("PAPER_LOG_PATH", "data/paper-runner-log.jsonl"))
        latest_path = Path(os.getenv("PAPER_LATEST_PATH", "data/paper-runner-latest.json"))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        latest_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(report, separators=(",", ":")) + "\n")
        latest_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        # Optional Discord/Slack webhook alert on new fills or arbs
        webhook = os.getenv("ALERT_WEBHOOK_URL", "").strip()
        new_fills = int(report["mm"]["new_fills_count"] or 0)
        arb_count = int(report["scanners"]["cross_venue_arbs_count"] or 0)
        if webhook and not dry_run and (new_fills > 0 or arb_count > 0):
            msg = (
                f"FlatLine Paper Runner [{report['proxy_version']}] — "
                f"fills: +{new_fills} (paired: {mm_summary.get('paired_round_trips', 0)}, "
                f"net: ${mm_summary.get('net_pnl_usd', 0.0):.2f}), "
                f"arbs: {arb_count}, gate: {gate['status']}"
            )
            try:
                await client.post(webhook, json={"content": msg, "text": msg}, timeout=10.0)
            except Exception:
                pass

        return report


def main() -> int:
    report = asyncio.run(run_cycle())
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
