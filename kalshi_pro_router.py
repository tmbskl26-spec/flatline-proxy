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
