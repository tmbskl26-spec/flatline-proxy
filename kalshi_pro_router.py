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
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Return Kalshi Pro-style screener rows (sub-cent spread, 5m taker flow, skew, gate status)."""
    now = time.time()
    seen = set(_STREAM_STATE.tickers) | set(_STREAM_STATE.trades) | set(_STREAM_STATE.yes_books) | set(_STREAM_STATE.no_books)
    rows = [_STREAM_STATE.snapshot(tk, now_ts=now) for tk in seen]
    if only_allowed:
        rows = [r for r in rows if r["allowed_for_mm"]]
    rows.sort(key=lambda r: (r["allowed_for_mm"], r["taker_5m_usd"], r["yes_size_usd"] + r["no_size_usd"]), reverse=True)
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


@router.get("/mm/pro/research-preview")
async def mm_pro_research_preview(
    sharp_weight: float = Query(0.70, ge=0.0, le=1.0, description="Blend weight on devigged sharp consensus"),
    trials: int = Query(5000, ge=500, le=20000, description="Monte Carlo simulation trials"),
    only_allowed: bool = Query(True, description="Only evaluate tickers passing mm_guards"),
    limit: int = Query(15, ge=1, le=50),
) -> dict[str, Any]:
    """Read-only, paper-only Monte Carlo + injury + sharp-book research preview for live streamed tickers."""
    import httpx
    import os
    from fair_value_research import InjuryContext, run_matchup_monte_carlo

    now = time.time()
    seen = set(_STREAM_STATE.tickers) | set(_STREAM_STATE.trades) | set(_STREAM_STATE.yes_books) | set(_STREAM_STATE.no_books)
    port = os.getenv("PORT", "8000")
    local_base = f"http://127.0.0.1:{port}"

    injury_counts: dict[str, int] = {}
    sharp_counts: dict[str, int] = {}
    rows: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=4.0) as client:
        for tk in sorted(seen):
            if len(rows) >= limit:
                break
            snap = _STREAM_STATE.snapshot(tk, now_ts=now)
            if only_allowed and not snap.get("allowed_for_mm"):
                continue
            mid_c = snap.get("mid_cents")
            bid = snap.get("yes_bid_dollars")
            ask = snap.get("yes_ask_dollars")
            if mid_c is None or bid is None or ask is None:
                continue
            sport = _series_to_sport(tk) or "nba"
            espn_sport = "cbb" if sport == "ncaab" else ("cfb" if sport == "ncaaf" else sport)

            if espn_sport not in injury_counts:
                try:
                    ir = await client.get(f"{local_base}/espn/injuries/{espn_sport}")
                    injury_counts[espn_sport] = int(ir.json().get("kill_switch_count", 0)) if ir.status_code == 200 else 0
                except Exception:
                    injury_counts[espn_sport] = 0

            if sport not in sharp_counts:
                try:
                    sr = await client.get(f"{local_base}/sharp/odds", params={"sport": espn_sport})
                    sharp_counts[sport] = int(sr.json().get("count", 0)) if sr.status_code == 200 else 0
                except Exception:
                    sharp_counts[sport] = 0

            base_p = max(0.01, min(0.99, float(mid_c) / 100.0))
            mc = run_matchup_monte_carlo(
                sport=sport,
                sharp_prob=base_p,
                injury=InjuryContext(team_kill_switches=injury_counts[espn_sport]),
                sharp_weight=sharp_weight,
                trials=trials,
                seed=42,
            )
            edge_c = round((mc["blended_fair_prob"] - base_p) * 100.0, 2)
            rows.append({
                "ticker": tk,
                "sport": sport,
                "mid_cents": mid_c,
                "spread_cents": snap.get("spread_cents"),
                "sharp_odds_rows_live": sharp_counts[sport],
                "league_injury_kill_switches": injury_counts[espn_sport],
                "sharp_prob": mc["sharp_prob"],
                "mc_prob": mc["mc_prob"],
                "mc_se": mc["mc_se"],
                "blended_fair_prob": mc["blended_fair_prob"],
                "edge_vs_mid_cents": edge_c,
                "weather_note": mc["weather"]["note"],
                "paper_only": True,
            })

    return {
        "ok": True,
        "execution_mode": "paper_only",
        "sharp_weight": sharp_weight,
        "trials": trials,
        "returned": len(rows),
        "rows": rows,
    }
