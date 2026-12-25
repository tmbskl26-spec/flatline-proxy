"""FlatLine Pro v9.16 — Paper Market-Maker Desk (Kalshi v2, paper mode only).

Implements a research-grounded two-sided market-making workflow:
1. GET /mm/select
   Ranks open Kalshi v2 single binary markets using 5 hard safety gates
   (spread 4-25c, price 15-85c, volume >= 50, >= 1.5h to close, live OFI/ATS
   toxicity check) and a 0-100 Maker Attractiveness Score.
2. POST /mm/paper/quote
   Opens or refreshes a strictly paper two-sided quote (YES bid + NO bid)
   anchored to microprice with Avellaneda-Stoikov inventory skew and exact
   per-series Kalshi maker fee math.
3. POST /mm/paper/tick
   Checks live Kalshi orderbook + recent trade prints, simulates realistic
   maker fills (deduplicated by trade_id), pairs YES+NO round-trips to lock in
   realized spread capture, tracks adverse-selection drift (mid - fill_price),
   and auto-widens or pauses quoting when live OFI/ATS flow turns toxic.
4. GET /mm/paper/state
   Returns full paper desk KPIs, active quotes, open inventory, and recent fills.
5. POST /mm/paper/reset
   Clears all paper desk state or removes a single ticker.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from hedge_ev_v9_4 import (
    HEADERS,
    HTTP_TIMEOUT,
    KALSHI_BASE,
    _get_series_fee_info,
    _kalshi_maker_fee_scaled,
    _parse_iso_ts,
    _to_cents,
)
from v9_15_research import _compute_ats_metrics, _extract_yes_no_asks_cents, _parse_ob_levels

router = APIRouter(tags=["flatline-v9-16-mm-desk"])

DEFAULT_MM_SERIES = "KXBTCD,KXETHD,KXSOLD,KXNBAGAME,KXNHLGAME,KXNCAAWBGAME"
MAX_ACTIVE_MARKETS = 100
MAX_FILL_HISTORY = 1000
MAX_SEEN_TRADES_PER_MARKET = 500
MM_STATE_PATH = os.getenv("MM_STATE_PATH", "/tmp/flatline_mm_state.json").strip() or "/tmp/flatline_mm_state.json"
MM_STATE_BLOB_URL = os.getenv("MM_STATE_BLOB_URL", "").strip()

# Paper-only state with atomic JSON persistence + optional Azure Blob HTTPS sync (zero real orders ever sent)
_MM_QUOTES: dict[str, dict[str, Any]] = {}
_MM_POSITIONS: dict[str, dict[str, Any]] = {}
_MM_FILLS: deque[dict[str, Any]] = deque(maxlen=MAX_FILL_HISTORY)
_MM_SEEN_TRADES: dict[str, deque[str]] = {}
_MM_BLOB_TASK: asyncio.Task[None] | None = None
_MM_PENDING_BLOB: tuple[str, int] | None = None
_MM_STATE_META: dict[str, Any] = {
    "path": MM_STATE_PATH,
    "backend": "azure_blob" if MM_STATE_BLOB_URL else ("tmp" if MM_STATE_PATH.startswith("/tmp/") else "file"),
    "blob_configured": bool(MM_STATE_BLOB_URL),
    "loaded_on_startup": False,
    "last_saved_ts": None,
    "last_error": None,
    "last_blob_sync_ts": None,
    "last_blob_error": None,
}


from mm_guards import clamp_fill_qty, compute_taker_skew_from_trades, passes_mm_screener_gate
from fee_engine import get_pm_us_maker_fee_mult

def _pm_us_maker_fee_mult() -> float:
    """Configurable Polymarket US maker fee multiplier (default 0.0)."""
    return get_pm_us_maker_fee_mult()


def _build_mm_state_payload() -> dict[str, Any]:
    return {
        "saved_at_ts": int(time.time()),
        "quotes": _MM_QUOTES,
        "positions": _MM_POSITIONS,
        "fills": list(_MM_FILLS),
        "seen_trades": {k: list(v) for k, v in _MM_SEEN_TRADES.items()},
    }


def _write_local_mm_state(payload_json: str, saved_at_ts: int) -> bool:
    path = Path(MM_STATE_PATH)
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".mm_state_", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload_json)
        os.replace(tmp_path, path)
        _MM_STATE_META["last_saved_ts"] = saved_at_ts
        _MM_STATE_META["last_error"] = None
        return True
    except Exception as exc:
        _MM_STATE_META["last_error"] = type(exc).__name__
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False


def _apply_mm_state_dict(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    quotes = data.get("quotes")
    positions = data.get("positions")
    fills = data.get("fills")
    seen = data.get("seen_trades")
    if isinstance(quotes, dict):
        _MM_QUOTES.clear()
        _MM_QUOTES.update(quotes)
    if isinstance(positions, dict):
        _MM_POSITIONS.clear()
        _MM_POSITIONS.update(positions)
    if isinstance(fills, list):
        _MM_FILLS.clear()
        for row in fills[:MAX_FILL_HISTORY]:
            if isinstance(row, dict):
                _MM_FILLS.append(row)
    if isinstance(seen, dict):
        _MM_SEEN_TRADES.clear()
        for k, vals in seen.items():
            if isinstance(vals, list):
                _MM_SEEN_TRADES[str(k)] = deque([str(x) for x in vals], maxlen=MAX_SEEN_TRADES_PER_MARKET)
    _MM_STATE_META["loaded_on_startup"] = True
    _MM_STATE_META["last_saved_ts"] = data.get("saved_at_ts")
    _MM_STATE_META["last_error"] = None
    return True


async def _put_mm_state_blob(payload_json: str, saved_at_ts: int) -> bool:
    if not MM_STATE_BLOB_URL:
        return False
    try:
        r = await _get_mm_client().put(
            MM_STATE_BLOB_URL,
            content=payload_json.encode("utf-8"),
            headers={"x-ms-blob-type": "BlockBlob", "Content-Type": "application/json"},
            timeout=8.0,
        )
        if r.status_code in (200, 201):
            _MM_STATE_META["last_blob_sync_ts"] = saved_at_ts
            _MM_STATE_META["last_blob_error"] = None
            return True
        _MM_STATE_META["last_blob_error"] = f"save:HTTP_{r.status_code}"
        return False
    except Exception as exc:
        _MM_STATE_META["last_blob_error"] = f"save:{type(exc).__name__}"
        return False


async def _drain_mm_blob_queue() -> None:
    global _MM_BLOB_TASK, _MM_PENDING_BLOB
    try:
        while _MM_PENDING_BLOB is not None:
            payload_json, saved_at_ts = _MM_PENDING_BLOB
            _MM_PENDING_BLOB = None
            await _put_mm_state_blob(payload_json, saved_at_ts)
    finally:
        _MM_BLOB_TASK = None


def _schedule_mm_blob_push(payload_json: str, saved_at_ts: int) -> None:
    global _MM_BLOB_TASK, _MM_PENDING_BLOB
    if not MM_STATE_BLOB_URL:
        return
    _MM_PENDING_BLOB = (payload_json, saved_at_ts)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _MM_BLOB_TASK is None or _MM_BLOB_TASK.done():
        _MM_BLOB_TASK = loop.create_task(_drain_mm_blob_queue())


async def load_mm_state_from_blob() -> bool:
    """Hydrate paper MM desk state from Azure Blob Storage over HTTPS on startup."""
    if not MM_STATE_BLOB_URL:
        return False
    try:
        r = await _get_mm_client().get(MM_STATE_BLOB_URL, timeout=8.0)
        if r.status_code == 404:
            _MM_STATE_META["last_blob_error"] = None
            return False
        if r.status_code != 200:
            _MM_STATE_META["last_blob_error"] = f"load:HTTP_{r.status_code}"
            return False
        text = r.text
        data = json.loads(text)
        if _apply_mm_state_dict(data):
            _write_local_mm_state(text, int(data.get("saved_at_ts") or int(time.time())))
            _MM_STATE_META["last_blob_sync_ts"] = int(time.time())
            _MM_STATE_META["last_blob_error"] = None
            return True
        _MM_STATE_META["last_blob_error"] = "load:InvalidJSON"
        return False
    except Exception as exc:
        _MM_STATE_META["last_blob_error"] = f"load:{type(exc).__name__}"
        return False


async def flush_mm_state_to_blob() -> None:
    """Ensure any pending background Blob sync completes before shutdown."""
    global _MM_BLOB_TASK
    if not MM_STATE_BLOB_URL:
        return
    if _MM_BLOB_TASK is not None and not _MM_BLOB_TASK.done():
        await _MM_BLOB_TASK
    elif _MM_PENDING_BLOB is not None:
        await _drain_mm_blob_queue()


def _save_mm_state() -> bool:
    """Atomically persist paper MM desk state locally and schedule Azure Blob sync if configured."""
    payload = _build_mm_state_payload()
    payload_json = json.dumps(payload, separators=(",", ":"))
    ok = _write_local_mm_state(payload_json, payload["saved_at_ts"])
    _schedule_mm_blob_push(payload_json, payload["saved_at_ts"])
    return ok


def _load_mm_state() -> bool:
    """Load persisted paper MM desk state from local disk if present and valid."""
    path = Path(MM_STATE_PATH)
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _apply_mm_state_dict(data)
    except Exception as exc:
        _MM_STATE_META["last_error"] = f"load:{type(exc).__name__}"
        return False


_load_mm_state()


class PaperQuoteRequest(BaseModel):
    ticker: str = Field(..., min_length=3, max_length=80)
    size: float = Field(5.0, ge=1.0, le=500.0)
    half_spread_cents: float = Field(3.0, ge=1.0, le=15.0)
    max_inventory: float = Field(25.0, ge=1.0, le=1000.0)
    skew_per_contract_cents: float = Field(0.25, ge=0.0, le=5.0)


class PaperResetRequest(BaseModel):
    ticker: str | None = None


def _classify_toxicity(ofi: float, ats_ratio: float, mechanical_flag: bool) -> str:
    """Classify live order-flow toxicity for maker quoting safety."""
    abs_ofi = abs(float(ofi or 0.0))
    ats = float(ats_ratio or 0.0)
    if abs_ofi >= 0.45 or ats >= 5.0:
        return "PAUSE"
    if abs_ofi >= 0.25 or ats >= 3.0 or bool(mechanical_flag):
        return "WIDEN"
    return "SAFE"


def _score_mm_candidate(
    *,
    yes_bid_cents: float | None,
    yes_ask_cents: float | None,
    volume: float,
    hours_to_close: float | None,
    maker_fee_cents: float = 0.0,
    has_maker_fee: bool = False,
    ofi: float | None = None,
    ats_ratio: float | None = None,
    mechanical_flag: bool = False,
    min_spread: float = 4.0,
    max_spread: float = 25.0,
    min_volume: float = 50.0,
    min_mid: float = 15.0,
    max_mid: float = 85.0,
    min_hours: float = 1.5,
) -> dict[str, Any]:
    """Apply 5 hard maker safety gates and compute a 0-100 attractiveness score."""
    if yes_bid_cents is None or yes_ask_cents is None:
        return {"eligible": False, "reject_reason": "missing_two_sided_book", "score": 0.0}
    if yes_bid_cents <= 0.0 or yes_ask_cents >= 100.0 or yes_ask_cents <= yes_bid_cents:
        return {"eligible": False, "reject_reason": "invalid_book", "score": 0.0}

    spread = round(yes_ask_cents - yes_bid_cents, 2)
    mid = round((yes_ask_cents + yes_bid_cents) / 2.0, 2)

    if has_maker_fee and spread < 2.0:
        return {"eligible": False, "reject_reason": "maker_fee_spread_floor<2c", "score": 0.0, "spread_cents": spread, "mid_cents": mid}
    if has_maker_fee and (spread - 2.0 * float(maker_fee_cents)) <= 0.0:
        return {"eligible": False, "reject_reason": "maker_fee_negative_net_spread", "score": 0.0, "spread_cents": spread, "mid_cents": mid}
    if spread < min_spread:
        return {"eligible": False, "reject_reason": f"spread_too_tight<{min_spread}c", "score": 0.0, "spread_cents": spread, "mid_cents": mid}
    if spread > max_spread:
        return {"eligible": False, "reject_reason": f"spread_too_wide>{max_spread}c", "score": 0.0, "spread_cents": spread, "mid_cents": mid}
    if mid < min_mid or mid > max_mid:
        return {"eligible": False, "reject_reason": "extreme_price_tail", "score": 0.0, "spread_cents": spread, "mid_cents": mid}
    if volume < min_volume:
        return {"eligible": False, "reject_reason": f"low_volume<{min_volume}", "score": 0.0, "spread_cents": spread, "mid_cents": mid}
    if hours_to_close is not None and hours_to_close < min_hours:
        return {"eligible": False, "reject_reason": f"too_close_to_expiry<{min_hours}h", "score": 0.0, "spread_cents": spread, "mid_cents": mid}

    # 1. Spread capture score (0-30): peaks at 8-12c spread
    if spread <= 10.0:
        spread_pts = 15.0 + ((spread - min_spread) / max(1.0, 10.0 - min_spread)) * 15.0
    else:
        spread_pts = max(8.0, 30.0 - ((spread - 10.0) / max(1.0, max_spread - 10.0)) * 22.0)

    # 2. Liquidity score (0-25): log-scaled volume
    liq_pts = min(25.0, max(0.0, (math.log10(max(1.0, volume)) - 1.5) * 10.5))

    # 3. Fee efficiency score (0-15): 0c maker fee earns full 15 pts
    fee_pts = max(0.0, 15.0 - maker_fee_cents * 4.0)

    # 4. Toxicity / book balance score (0-20)
    if ofi is not None and ats_ratio is not None:
        tox_status = _classify_toxicity(ofi, ats_ratio, mechanical_flag)
        abs_ofi = abs(float(ofi))
        tox_pts = max(0.0, 20.0 - abs_ofi * 22.0 - max(0.0, float(ats_ratio) - 2.0) * 2.5 - (4.0 if mechanical_flag else 0.0))
    else:
        tox_status = "UNCHECKED"
        tox_pts = 12.0

    # 5. Center-of-book & horizon score (0-10)
    dist_center = abs(mid - 50.0) / 35.0
    center_pts = max(0.0, 6.0 * (1.0 - min(1.0, dist_center)))
    if hours_to_close is None:
        horizon_pts = 2.0
    elif 3.0 <= hours_to_close <= 72.0:
        horizon_pts = 4.0
    elif hours_to_close < 3.0:
        horizon_pts = 2.0
    else:
        horizon_pts = 2.5

    total = round(min(100.0, max(0.0, spread_pts + liq_pts + fee_pts + tox_pts + center_pts + horizon_pts)), 1)

    return {
        "eligible": True,
        "reject_reason": None,
        "score": total,
        "spread_cents": spread,
        "mid_cents": mid,
        "toxicity_status": tox_status,
        "has_maker_fee": bool(has_maker_fee),
        "maker_fee_tier": "MAKER_FEE_175" if has_maker_fee else "ZERO_MAKER",
        "score_breakdown": {
            "spread_pts": round(spread_pts, 1),
            "liquidity_pts": round(liq_pts, 1),
            "fee_pts": round(fee_pts, 1),
            "toxicity_pts": round(tox_pts, 1),
            "center_horizon_pts": round(center_pts + horizon_pts, 1),
        },
    }


def _logit_skew_reservation_cents(
    anchor_cents: float,
    net_yes_inventory: float,
    skew_gamma: float = 0.04,
) -> float:
    """Bounded log-odds inventory skew strictly inside (1.01, 98.99) cents."""
    p = max(0.0102, min(0.9898, float(anchor_cents) / 100.0))
    logit_p = math.log(p / (1.0 - p))
    logit_r = logit_p - float(skew_gamma) * float(net_yes_inventory)
    logit_r = max(-4.58, min(4.58, logit_r))
    res = 100.0 / (1.0 + math.exp(-logit_r))
    return round(max(1.02, min(98.98, res)), 2)


def _compute_mm_quotes(
    *,
    anchor_cents: float,
    net_yes_inventory: float,
    half_spread_cents: float = 3.0,
    skew_per_contract_cents: float = 0.25,
    max_inventory: float = 25.0,
    toxicity_status: str = "SAFE",
    fee_multiplier: float = 1.0,
    has_maker_fee: bool = False,
) -> dict[str, Any]:
    """Compute inventory-skewed two-sided resting quotes (YES bid + NO bid)."""
    eff_half = float(half_spread_cents)
    paused = toxicity_status == "PAUSE"
    if toxicity_status == "WIDEN":
        eff_half += 2.0

    # Bounded log-odds inventory skew (symmetric at 50c, compresses near 1c/99c tails)
    skew_gamma = max(0.0, float(skew_per_contract_cents) / 25.0)
    reservation = _logit_skew_reservation_cents(anchor_cents, net_yes_inventory, skew_gamma=skew_gamma)
    skew = round(float(anchor_cents) - reservation, 2)

    yes_bid = math.floor(max(1.0, min(98.0, reservation - eff_half)))
    yes_ask = math.ceil(max(2.0, min(99.0, reservation + eff_half)))
    if yes_ask <= yes_bid:
        if yes_bid > 1:
            yes_bid -= 1
        else:
            yes_ask = min(99, yes_bid + 1)

    no_bid = 100 - yes_ask
    paired_cost = yes_bid + no_bid
    gross_pair_spread = 100 - paired_cost
    pair_fee_cents = round(
        (_kalshi_maker_fee_scaled(1.0, yes_bid / 100.0, fee_multiplier, has_maker_fee)
         + _kalshi_maker_fee_scaled(1.0, no_bid / 100.0, fee_multiplier, has_maker_fee)) * 100.0,
        2,
    )
    net_pair_spread = round(gross_pair_spread - pair_fee_cents, 2)

    quote_yes_enabled = (not paused) and (net_yes_inventory < max_inventory)
    quote_no_enabled = (not paused) and (net_yes_inventory > -max_inventory)

    return {
        "status": "PAUSED_TOXIC" if paused else ("WIDENED" if toxicity_status == "WIDEN" else "QUOTING"),
        "anchor_cents": round(float(anchor_cents), 2),
        "reservation_cents": round(reservation, 2),
        "inventory_skew_cents": round(skew, 2),
        "effective_half_spread_cents": round(eff_half, 2),
        "yes_bid_cents": int(yes_bid),
        "yes_ask_cents": int(yes_ask),
        "no_bid_cents": int(no_bid),
        "paired_cost_cents": int(paired_cost),
        "gross_pair_spread_cents": int(gross_pair_spread),
        "maker_fee_cents_per_pair": pair_fee_cents,
        "net_pair_spread_cents": net_pair_spread,
        "quote_yes_enabled": quote_yes_enabled,
        "quote_no_enabled": quote_no_enabled,
        "skew_model": "logit_bounded",
        "order_flags": {
            "post_only": True,
            "time_in_force": "good_till_canceled",
            "cancel_order_on_pause": True,
        },
    }


def _empty_position(ticker: str) -> dict[str, Any]:
    return {
        "ticker": ticker,
        "yes_qty": 0.0,
        "no_qty": 0.0,
        "yes_avg_cents": 0.0,
        "no_avg_cents": 0.0,
        "paired_qty": 0.0,
        "realized_spread_cents": 0.0,
        "fees_cents": 0.0,
        "fill_count": 0,
        "last_mid_cents": None,
        "adverse_drift_sum_cents": 0.0,
    }


def _apply_paper_fill(
    pos: dict[str, Any],
    *,
    side: str,
    price_cents: float,
    qty: float,
    fee_cents: float,
    mid_at_fill_cents: float | None,
) -> dict[str, Any]:
    """Apply a simulated maker fill and immediately pair YES+NO into realized spread capture."""
    s = side.upper()
    q = max(0.0, float(qty))
    px = max(1.0, min(99.0, float(price_cents)))
    if q <= 0.0:
        return {"paired_now": 0.0, "realized_now_cents": 0.0, "adverse_drift_cents": 0.0}

    if s == "YES":
        total_cost = pos["yes_qty"] * pos["yes_avg_cents"] + q * px
        pos["yes_qty"] = round(pos["yes_qty"] + q, 4)
        pos["yes_avg_cents"] = round(total_cost / pos["yes_qty"], 4) if pos["yes_qty"] > 0 else 0.0
    else:
        total_cost = pos["no_qty"] * pos["no_avg_cents"] + q * px
        pos["no_qty"] = round(pos["no_qty"] + q, 4)
        pos["no_avg_cents"] = round(total_cost / pos["no_qty"], 4) if pos["no_qty"] > 0 else 0.0

    pos["fees_cents"] = round(pos["fees_cents"] + float(fee_cents), 4)
    pos["fill_count"] += 1

    # Pair matching YES + NO contracts to lock in spread capture ($1.00 payout - combined avg cost)
    paired_now = min(pos["yes_qty"], pos["no_qty"])
    realized_now_cents = 0.0
    if paired_now > 0.0:
        gross_spread_per_ctr = 100.0 - (pos["yes_avg_cents"] + pos["no_avg_cents"])
        realized_now_cents = round(gross_spread_per_ctr * paired_now, 4)
        pos["realized_spread_cents"] = round(pos["realized_spread_cents"] + realized_now_cents, 4)
        pos["paired_qty"] = round(pos["paired_qty"] + paired_now, 4)
        pos["yes_qty"] = round(pos["yes_qty"] - paired_now, 4)
        pos["no_qty"] = round(pos["no_qty"] - paired_now, 4)
        if pos["yes_qty"] <= 1e-6:
            pos["yes_qty"] = 0.0
            pos["yes_avg_cents"] = 0.0
        if pos["no_qty"] <= 1e-6:
            pos["no_qty"] = 0.0
            pos["no_avg_cents"] = 0.0

    # Positive drift = market moved in our favor after fill; negative = adverse selection
    drift = 0.0
    if mid_at_fill_cents is not None:
        if s == "YES":
            drift = round(float(mid_at_fill_cents) - px, 2)
        else:
            drift = round((100.0 - float(mid_at_fill_cents)) - px, 2)
        pos["adverse_drift_sum_cents"] = round(pos["adverse_drift_sum_cents"] + drift, 2)

    return {
        "paired_now": round(paired_now, 4),
        "realized_now_cents": round(realized_now_cents, 2),
        "adverse_drift_cents": drift,
    }


def _position_snapshot(pos: dict[str, Any]) -> dict[str, Any]:
    """Compute mark-to-market unrealized and net P&L for a paper MM position."""
    last_mid = pos.get("last_mid_cents")
    net_yes = round(pos["yes_qty"] - pos["no_qty"], 4)
    unrealized_cents = 0.0
    if last_mid is not None:
        if pos["yes_qty"] > 0:
            unrealized_cents += (float(last_mid) - pos["yes_avg_cents"]) * pos["yes_qty"]
        if pos["no_qty"] > 0:
            unrealized_cents += ((100.0 - float(last_mid)) - pos["no_avg_cents"]) * pos["no_qty"]
    unrealized_cents = round(unrealized_cents, 2)
    net_cents = round(pos["realized_spread_cents"] + unrealized_cents - pos["fees_cents"], 2)
    avg_drift = round(pos["adverse_drift_sum_cents"] / pos["fill_count"], 2) if pos["fill_count"] > 0 else 0.0

    return {
        **pos,
        "net_yes_inventory": net_yes,
        "unrealized_mtm_cents": unrealized_cents,
        "net_pnl_cents": net_cents,
        "net_pnl_usd": round(net_cents / 100.0, 4),
        "realized_spread_usd": round(pos["realized_spread_cents"] / 100.0, 4),
        "fees_usd": round(pos["fees_cents"] / 100.0, 4),
        "avg_adverse_drift_cents": avg_drift,
    }


async def _fetch_live_book_and_flow(client: httpx.AsyncClient, ticker: str, depth: int = 10, trades_limit: int = 40) -> dict[str, Any]:
    mkt_task = client.get(f"{KALSHI_BASE}/markets/{ticker}")
    ob_task = client.get(f"{KALSHI_BASE}/markets/{ticker}/orderbook", params={"depth": depth})
    tr_task = client.get(f"{KALSHI_BASE}/markets/trades", params={"ticker": ticker, "limit": trades_limit})
    mkt_r, ob_r, tr_r = await asyncio.gather(mkt_task, ob_task, tr_task, return_exceptions=True)

    if isinstance(mkt_r, Exception) or mkt_r.status_code >= 400:
        raise HTTPException(status_code=404, detail=f"Kalshi market not found: {ticker}")

    mkt = mkt_r.json().get("market", {})
    ob_payload = ob_r.json() if (not isinstance(ob_r, Exception) and ob_r.status_code == 200) else {}
    tr_payload = tr_r.json() if (not isinstance(tr_r, Exception) and tr_r.status_code == 200) else {}

    ob_root = ob_payload.get("orderbook_fp") or ob_payload.get("orderbook") or {}
    yes_levels = _parse_ob_levels(ob_root.get("yes_dollars") or ob_root.get("yes"))
    no_levels = _parse_ob_levels(ob_root.get("no_dollars") or ob_root.get("no"))

    yes_bid_top = yes_levels[0][0] if yes_levels else _to_cents(mkt.get("yes_bid_dollars") if mkt.get("yes_bid_dollars") is not None else mkt.get("yes_bid"))
    yes_bid_qty = yes_levels[0][1] if yes_levels else 0.0
    no_bid_top = no_levels[0][0] if no_levels else None
    no_bid_qty = no_levels[0][1] if no_levels else 0.0
    yes_ask_top = round(100.0 - no_bid_top, 2) if no_bid_top is not None else _extract_yes_no_asks_cents(mkt)[0]

    mid_cents: float | None = None
    if yes_bid_top is not None and yes_ask_top is not None and yes_ask_top > yes_bid_top:
        mid_cents = round((yes_bid_top + yes_ask_top) / 2.0, 2)

    microprice_cents = mid_cents
    if yes_bid_top is not None and yes_ask_top is not None and (yes_bid_qty + no_bid_qty) > 0.0:
        microprice_cents = round(
            (yes_bid_top * no_bid_qty + yes_ask_top * yes_bid_qty) / (yes_bid_qty + no_bid_qty),
            2,
        )

    yes_depth = sum(q for _, q in yes_levels)
    no_depth = sum(q for _, q in no_levels)
    total_depth = yes_depth + no_depth
    ofi = round((yes_depth - no_depth) / total_depth, 4) if total_depth > 0.0 else 0.0

    trades = tr_payload.get("trades", [])
    ats = _compute_ats_metrics(trades)
    tox = _classify_toxicity(ofi, ats["ats_ratio"], ats["mechanical_flow_flag"])

    return {
        "market": mkt,
        "yes_bid_cents": yes_bid_top,
        "yes_ask_cents": yes_ask_top,
        "mid_cents": mid_cents,
        "microprice_cents": microprice_cents,
        "ofi": ofi,
        "ats": ats,
        "toxicity_status": tox,
        "trades": trades,
    }


@router.get("/mm/select")
async def mm_select_candidates(
    series: str = Query(DEFAULT_MM_SERIES, description="Comma-separated Kalshi series tickers"),
    min_spread: float = Query(4.0, ge=2.0, le=20.0),
    max_spread: float = Query(25.0, ge=5.0, le=45.0),
    min_volume: float = Query(50.0, ge=0.0),
    min_hours: float = Query(1.5, ge=0.0, le=48.0),
    top_live_check: int = Query(12, ge=0, le=25, description="Live OFI/ATS toxicity checks on top N"),
    limit_per_series: int = Query(50, ge=10, le=150),
) -> dict[str, Any]:
    """Select and rank the best Kalshi v2 single markets for two-sided maker paper trading."""
    series_list = [s.strip().upper() for s in series.split(",") if s.strip()]
    if not series_list:
        raise HTTPException(status_code=400, detail="At least one series ticker is required.")

    now_ts = int(time.time())
    reject_counts: dict[str, int] = {}
    prelim: list[dict[str, Any]] = []

    client = _get_mm_client()
    if True:
        async def _fetch_series(ser: str) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
            fee_info = await _get_series_fee_info(client, ser)
            mkts: list[dict[str, Any]] = []
            try:
                # Query /events with nested markets first so multi-strike crypto ladders
                # expose their liquid ATM strikes instead of only the first 50 dead OTM rows.
                r_ev = await client.get(
                    f"{KALSHI_BASE}/events",
                    params={
                        "series_ticker": ser,
                        "status": "open",
                        "with_nested_markets": "true",
                        "limit": min(25, max(10, limit_per_series // 2)),
                    },
                )
                if r_ev.status_code == 200:
                    for ev in (r_ev.json() or {}).get("events") or []:
                        for m in ev.get("markets") or []:
                            if str(m.get("status") or "").lower() in ("open", "active"):
                                mkts.append(m)
                if not mkts:
                    r = await client.get(
                        f"{KALSHI_BASE}/markets",
                        params={"series_ticker": ser, "status": "open", "limit": limit_per_series},
                    )
                    r.raise_for_status()
                    mkts = r.json().get("markets", [])
            except Exception:
                mkts = []
            return ser, mkts, fee_info

        series_results = await asyncio.gather(*(_fetch_series(s) for s in series_list))

        for ser, mkts, fee_info in series_results:
            fm = float(fee_info.get("fee_multiplier") or 1.0)
            has_mf = bool(fee_info.get("has_maker_fee"))
            for m in mkts:
                tk = str(m.get("ticker") or "")
                if not tk:
                    continue
                yes_bid = _to_cents(m.get("yes_bid_dollars") if m.get("yes_bid_dollars") is not None else m.get("yes_bid"))
                yes_ask, _ = _extract_yes_no_asks_cents(m)
                raw_vol = m.get("volume_fp") if m.get("volume_fp") is not None else m.get("volume")
                try:
                    vol = float(raw_vol or 0.0)
                except (TypeError, ValueError):
                    vol = 0.0
                close_ts = _parse_iso_ts(m.get("close_time") or m.get("expiration_time"))
                hours_to_close = ((close_ts - now_ts) / 3600.0) if (close_ts is not None and close_ts > now_ts) else (0.0 if close_ts is not None else None)
                mid_est = ((yes_bid + yes_ask) / 200.0) if (yes_bid and yes_ask) else 0.5
                mf_cents = round(_kalshi_maker_fee_scaled(1.0, mid_est, fm, has_mf) * 100.0, 2)

                scored = _score_mm_candidate(
                    yes_bid_cents=yes_bid,
                    yes_ask_cents=yes_ask,
                    volume=vol,
                    hours_to_close=hours_to_close,
                    maker_fee_cents=mf_cents,
                    has_maker_fee=has_mf,
                    min_spread=min_spread,
                    max_spread=max_spread,
                    min_volume=min_volume,
                    min_hours=min_hours,
                )
                if not scored["eligible"]:
                    rk = scored["reject_reason"] or "rejected"
                    reject_counts[rk] = reject_counts.get(rk, 0) + 1
                    continue

                prelim.append({
                    "ticker": tk,
                    "series": ser,
                    "title": m.get("title") or "",
                    "volume": round(vol, 1),
                    "hours_to_close": round(hours_to_close, 1) if hours_to_close is not None else None,
                    "yes_bid_cents": yes_bid,
                    "yes_ask_cents": yes_ask,
                    "spread_cents": scored["spread_cents"],
                    "mid_cents": scored["mid_cents"],
                    "maker_fee_cents": mf_cents,
                    "fee_multiplier": fm,
                    "has_maker_fee": has_mf,
                    "maker_fee_tier": scored["maker_fee_tier"],
                    "score": scored["score"],
                    "toxicity_status": scored["toxicity_status"],
                    "score_breakdown": scored["score_breakdown"],
                })

        prelim.sort(key=lambda x: x["score"], reverse=True)

        # Run live orderbook + OFI/ATS toxicity check on top N finalists
        if top_live_check > 0 and prelim:
            finalists = prelim[:top_live_check]
            checks = await asyncio.gather(
                *(_fetch_live_book_and_flow(client, c["ticker"], depth=10, trades_limit=30) for c in finalists),
                return_exceptions=True,
            )
            for cand, res in zip(finalists, checks):
                if isinstance(res, Exception):
                    continue
                rescored = _score_mm_candidate(
                    yes_bid_cents=res["yes_bid_cents"] if res["yes_bid_cents"] is not None else cand["yes_bid_cents"],
                    yes_ask_cents=res["yes_ask_cents"] if res["yes_ask_cents"] is not None else cand["yes_ask_cents"],
                    volume=cand["volume"],
                    hours_to_close=cand["hours_to_close"],
                    maker_fee_cents=cand["maker_fee_cents"],
                    has_maker_fee=cand["has_maker_fee"],
                    ofi=res["ofi"],
                    ats_ratio=res["ats"]["ats_ratio"],
                    mechanical_flag=res["ats"]["mechanical_flow_flag"],
                    min_spread=min_spread,
                    max_spread=max_spread,
                    min_volume=min_volume,
                    min_hours=min_hours,
                )
                if rescored["eligible"]:
                    cand["score"] = rescored["score"]
                    cand["spread_cents"] = rescored["spread_cents"]
                    cand["mid_cents"] = rescored["mid_cents"]
                    cand["toxicity_status"] = rescored["toxicity_status"]
                    cand["maker_fee_tier"] = rescored["maker_fee_tier"]
                    cand["score_breakdown"] = rescored["score_breakdown"]
                cand["ofi"] = res["ofi"]
                cand["microprice_cents"] = res["microprice_cents"]
                cand["ats_ratio"] = res["ats"]["ats_ratio"]
                cand["mechanical_flow_flag"] = res["ats"]["mechanical_flow_flag"]
                skew = compute_taker_skew_from_trades(res.get("trades", []), lookback_sec=300, now_ts=now_ts)
                cand["yes_taker_pct"] = skew.get("yes_taker_pct")
                cand["taker_5m_contracts"] = skew.get("taker_5m_contracts")
                cand["taker_5m_usd"] = skew.get("taker_5m_usd")
                half_sp = max(2.0, min(6.0, round(cand["spread_cents"] * 0.4, 1)))
                anchor = res["microprice_cents"] if res["microprice_cents"] is not None else cand["mid_cents"]
                cand["suggested_quote"] = _compute_mm_quotes(
                    anchor_cents=anchor,
                    net_yes_inventory=0.0,
                    half_spread_cents=half_sp,
                    toxicity_status=cand["toxicity_status"],
                    fee_multiplier=cand["fee_multiplier"],
                    has_maker_fee=cand["has_maker_fee"],
                )

    prelim.sort(key=lambda x: (x.get("toxicity_status") != "PAUSE", x["score"]), reverse=True)
    return {
        "as_of_ts": now_ts,
        "execution_mode": "paper",
        "series": series_list,
        "gates": {
            "spread_cents": [min_spread, max_spread],
            "price_mid_cents": [15.0, 85.0],
            "min_volume": min_volume,
            "min_hours_to_close": min_hours,
        },
        "eligible_count": len(prelim),
        "reject_counts": reject_counts,
        "candidates": prelim[:30],
    }


@router.post("/mm/paper/quote")
async def mm_paper_quote(req: PaperQuoteRequest) -> dict[str, Any]:
    """Place or update a strictly paper two-sided quote on a Kalshi v2 ticker."""
    tk = req.ticker.strip().upper()
    if tk not in _MM_QUOTES and len(_MM_QUOTES) >= MAX_ACTIVE_MARKETS:
        raise HTTPException(status_code=400, detail=f"Paper desk cap reached ({MAX_ACTIVE_MARKETS} markets).")

    client = _get_mm_client()
    live = await _fetch_live_book_and_flow(client, tk, depth=10, trades_limit=30)
    series_ticker = str(live["market"].get("series_ticker") or tk.split("-")[0])
    fee_info = await _get_series_fee_info(client, series_ticker)

    fm = float(fee_info.get("fee_multiplier") or 1.0)
    has_mf = bool(fee_info.get("has_maker_fee"))
    pos = _MM_POSITIONS.setdefault(tk, _empty_position(tk))
    if live["mid_cents"] is not None:
        pos["last_mid_cents"] = live["mid_cents"]

    anchor = live["microprice_cents"] if live["microprice_cents"] is not None else (live["mid_cents"] or 50.0)
    net_yes = pos["yes_qty"] - pos["no_qty"]
    q = _compute_mm_quotes(
        anchor_cents=anchor,
        net_yes_inventory=net_yes,
        half_spread_cents=req.half_spread_cents,
        skew_per_contract_cents=req.skew_per_contract_cents,
        max_inventory=req.max_inventory,
        toxicity_status=live["toxicity_status"],
        fee_multiplier=fm,
        has_maker_fee=has_mf,
    )

    now_ts = int(time.time())
    # Seed seen trade IDs on creation so historical trades don't cause fake instant fills
    seen = _MM_SEEN_TRADES.setdefault(tk, deque(maxlen=MAX_SEEN_TRADES_PER_MARKET))
    if tk not in _MM_QUOTES:
        for t in live["trades"]:
            tid = str(t.get("trade_id") or "")
            if tid and tid not in seen:
                seen.append(tid)

    entry = {
        "ticker": tk,
        "series": series_ticker,
        "title": live["market"].get("title") or "",
        "size": req.size,
        "half_spread_cents": req.half_spread_cents,
        "max_inventory": req.max_inventory,
        "skew_per_contract_cents": req.skew_per_contract_cents,
        "fee_multiplier": fm,
        "has_maker_fee": has_mf,
        "quoted_at_ts": now_ts,
        "last_tick_ts": now_ts,
        "ofi": live["ofi"],
        "ats_ratio": live["ats"]["ats_ratio"],
        "toxicity_status": live["toxicity_status"],
        "quote": q,
    }
    _MM_QUOTES[tk] = entry
    _save_mm_state()
    return {
        "execution_mode": "paper",
        "quote_entry": entry,
        "position": _position_snapshot(pos),
    }


@router.post("/mm/paper/tick")
async def mm_paper_tick(
    ticker: str | None = Query(None, description="Optional single ticker; omit to tick all"),
    fill_model: str = Query("strict", pattern="^(strict|touch)$", description="strict requires trade-through + queue_haircut; touch uses legacy <= / >="),
    queue_haircut: float = Query(0.5, ge=0.05, le=1.0, description="Fraction of traded print size assumed fillable behind queue in strict mode"),
) -> dict[str, Any]:
    """Poll live prints & orderbook, simulate realistic maker fills, and refresh skewed quotes."""
    if ticker:
        tk = ticker.strip().upper()
        if tk not in _MM_QUOTES:
            raise HTTPException(status_code=404, detail=f"No active paper quote for {tk}.")
        targets = [tk]
    else:
        targets = list(_MM_QUOTES.keys())

    if not targets:
        return {
            "execution_mode": "paper",
            "fill_model": fill_model,
            "queue_haircut": queue_haircut,
            "ticked": 0,
            "new_fills": [],
            "desk": _build_desk_snapshot(),
        }

    new_fills: list[dict[str, Any]] = []
    now_ts = int(time.time())
    strict = fill_model == "strict"

    client = _get_mm_client()
    results = await asyncio.gather(
        *(_fetch_live_book_and_flow(client, tk, depth=10, trades_limit=40) for tk in targets),
        return_exceptions=True,
    )

    for tk, res in zip(targets, results):
        if isinstance(res, Exception):
            continue
        entry = _MM_QUOTES[tk]
        pos = _MM_POSITIONS.setdefault(tk, _empty_position(tk))
        seen = _MM_SEEN_TRADES.setdefault(tk, deque(maxlen=MAX_SEEN_TRADES_PER_MARKET))
        seen_set = set(seen)
        q_prev = entry["quote"]
        fm = float(entry["fee_multiplier"])
        has_mf = bool(entry["has_maker_fee"])
        mid_now = res["mid_cents"]
        if mid_now is not None:
            pos["last_mid_cents"] = mid_now

        # Evaluate newest live prints strictly after quote creation
        for t in res["trades"]:
            tid = str(t.get("trade_id") or "")
            if tid and tid in seen_set:
                continue
            if tid:
                seen.append(tid)
                seen_set.add(tid)

            taker_side = str(t.get("taker_side") or "").lower()
            yes_px = _to_cents(t.get("yes_price_dollars") if t.get("yes_price_dollars") is not None else t.get("yes_price"))
            no_px = _to_cents(t.get("no_price_dollars") if t.get("no_price_dollars") is not None else t.get("no_price"))
            if no_px is None and yes_px is not None:
                no_px = round(100.0 - yes_px, 2)
            raw_sz = t.get("count_fp") if t.get("count_fp") is not None else t.get("count")
            try:
                sz = float(raw_sz or 0.0)
            except (TypeError, ValueError):
                continue
            if sz <= 0.0:
                continue

            eff_sz = (sz * queue_haircut) if strict else sz
            fill_qty = round(min(float(entry["size"]), eff_sz), 2)
            if fill_qty <= 0.0:
                continue
            # If taker sells YES (taker_side == 'no'), our resting YES bid gets filled:
            # strict mode requires trade-through (< yes_bid); touch mode accepts <= yes_bid.
            yes_hit = (
                yes_px < q_prev["yes_bid_cents"]
                if strict
                else yes_px <= q_prev["yes_bid_cents"]
            ) if yes_px is not None else False
            no_hit = (
                yes_px > q_prev["yes_ask_cents"]
                if strict
                else yes_px >= q_prev["yes_ask_cents"]
            ) if yes_px is not None else False

            if taker_side == "no" and q_prev["quote_yes_enabled"] and yes_hit:
                yes_fill_qty = clamp_fill_qty(eff_sz, float(entry["size"]), pos, "YES", float(entry["max_inventory"]))
                if yes_fill_qty <= 0.0:
                    continue
                fill_px = float(q_prev["yes_bid_cents"])
                fee_c = round(_kalshi_maker_fee_scaled(yes_fill_qty, fill_px / 100.0, fm, has_mf) * 100.0, 2)
                outcome = _apply_paper_fill(pos, side="YES", price_cents=fill_px, qty=yes_fill_qty, fee_cents=fee_c, mid_at_fill_cents=mid_now)
                rec = {
                    "ts": now_ts,
                    "trade_id": tid or f"paper-{now_ts}",
                    "ticker": tk,
                    "side": "YES",
                    "qty": yes_fill_qty,
                    "price_cents": fill_px,
                    "fee_cents": fee_c,
                    "mid_cents": mid_now,
                    "fill_model": fill_model,
                    **outcome,
                }
                _MM_FILLS.appendleft(rec)
                new_fills.append(rec)
            # If taker buys YES (taker_side == 'yes'), our resting NO bid (equivalent to YES ask) gets filled.
            elif taker_side == "yes" and q_prev["quote_no_enabled"] and no_hit:
                no_fill_qty = clamp_fill_qty(eff_sz, float(entry["size"]), pos, "NO", float(entry["max_inventory"]))
                if no_fill_qty <= 0.0:
                    continue
                fill_px = float(q_prev["no_bid_cents"])
                fee_c = round(_kalshi_maker_fee_scaled(no_fill_qty, fill_px / 100.0, fm, has_mf) * 100.0, 2)
                outcome = _apply_paper_fill(pos, side="NO", price_cents=fill_px, qty=no_fill_qty, fee_cents=fee_c, mid_at_fill_cents=mid_now)
                rec = {
                    "ts": now_ts,
                    "trade_id": tid or f"paper-{now_ts}",
                    "ticker": tk,
                    "side": "NO",
                    "qty": no_fill_qty,
                    "price_cents": fill_px,
                    "fee_cents": fee_c,
                    "mid_cents": mid_now,
                    "fill_model": fill_model,
                    **outcome,
                }
                _MM_FILLS.appendleft(rec)
                new_fills.append(rec)

        # Refresh skewed quotes for next tick
        anchor = res["microprice_cents"] if res["microprice_cents"] is not None else (mid_now or q_prev["anchor_cents"])
        net_yes = pos["yes_qty"] - pos["no_qty"]
        entry["quote"] = _compute_mm_quotes(
            anchor_cents=anchor,
            net_yes_inventory=net_yes,
            half_spread_cents=entry["half_spread_cents"],
            skew_per_contract_cents=entry["skew_per_contract_cents"],
            max_inventory=entry["max_inventory"],
            toxicity_status=res["toxicity_status"],
            fee_multiplier=fm,
            has_maker_fee=has_mf,
        )
        entry["ofi"] = res["ofi"]
        entry["ats_ratio"] = res["ats"]["ats_ratio"]
        entry["toxicity_status"] = res["toxicity_status"]
        entry["last_tick_ts"] = now_ts

    _save_mm_state()
    return {
        "execution_mode": "paper",
        "fill_model": fill_model,
        "queue_haircut": queue_haircut,
        "ticked": len(targets),
        "new_fills_count": len(new_fills),
        "new_fills": new_fills,
        "desk": _build_desk_snapshot(),
    }


def _build_desk_snapshot() -> dict[str, Any]:
    positions = [_position_snapshot(p) for p in _MM_POSITIONS.values()]
    total_paired = round(sum(p["paired_qty"] for p in positions), 2)
    total_realized_c = round(sum(p["realized_spread_cents"] for p in positions), 2)
    total_unrealized_c = round(sum(p["unrealized_mtm_cents"] for p in positions), 2)
    total_fees_c = round(sum(p["fees_cents"] for p in positions), 2)
    total_net_c = round(total_realized_c + total_unrealized_c - total_fees_c, 2)
    total_fills = sum(p["fill_count"] for p in positions)
    drift_sum = sum(p["adverse_drift_sum_cents"] for p in positions)
    avg_drift = round(drift_sum / total_fills, 2) if total_fills > 0 else 0.0

    return {
        "execution_mode": "paper",
        "summary": {
            "active_quotes": len(_MM_QUOTES),
            "total_fills": total_fills,
            "paired_round_trips": total_paired,
            "realized_spread_usd": round(total_realized_c / 100.0, 4),
            "unrealized_mtm_usd": round(total_unrealized_c / 100.0, 4),
            "fees_usd": round(total_fees_c / 100.0, 4),
            "net_pnl_usd": round(total_net_c / 100.0, 4),
            "avg_adverse_drift_cents": avg_drift,
        },
        "persistence": {
            "path": _MM_STATE_META["path"],
            "backend": _MM_STATE_META["backend"],
            "blob_configured": bool(_MM_STATE_META["blob_configured"]),
            "is_ephemeral_tmp": (not MM_STATE_BLOB_URL) and str(_MM_STATE_META["path"]).startswith("/tmp/"),
            "loaded_on_startup": bool(_MM_STATE_META["loaded_on_startup"]),
            "last_saved_ts": _MM_STATE_META["last_saved_ts"],
            "last_error": _MM_STATE_META["last_error"],
            "last_blob_sync_ts": _MM_STATE_META["last_blob_sync_ts"],
            "last_blob_error": _MM_STATE_META["last_blob_error"],
        },
        "quotes": list(_MM_QUOTES.values()),
        "positions": positions,
        "recent_fills": list(_MM_FILLS)[:50],
    }


@router.get("/mm/paper/state")
async def mm_paper_state() -> dict[str, Any]:
    """Return full Paper Market-Maker Desk state, KPIs, open inventory, and fills."""
    return _build_desk_snapshot()


@router.post("/mm/paper/reset")
async def mm_paper_reset(req: PaperResetRequest) -> dict[str, Any]:
    """Reset the entire paper desk or remove a single ticker."""
    if req.ticker:
        tk = req.ticker.strip().upper()
        _MM_QUOTES.pop(tk, None)
        _MM_POSITIONS.pop(tk, None)
        _MM_SEEN_TRADES.pop(tk, None)
        _save_mm_state()
        return {"execution_mode": "paper", "removed": tk, "desk": _build_desk_snapshot()}
    _MM_QUOTES.clear()
    _MM_POSITIONS.clear()
    _MM_SEEN_TRADES.clear()
    _MM_FILLS.clear()
    _save_mm_state()
    return {"execution_mode": "paper", "reset": True, "desk": _build_desk_snapshot()}


def _build_mm_sync_rows(positions: list[dict[str, Any]], as_of_ts: int | None = None) -> list[dict[str, Any]]:
    """Build clean Google Sheet webhook rows for positions with paired round-trips."""
    ts = int(as_of_ts if as_of_ts is not None else time.time())
    rows: list[dict[str, Any]] = []
    for raw in positions:
        p = _position_snapshot(raw) if "net_pnl_usd" not in raw else raw
        if float(p.get("paired_qty") or 0.0) <= 0.0:
            continue
        rows.append({
            "type": "mm_roundtrip",
            "timestamp": ts,
            "execution_mode": "paper",
            "venue": "kalshi_v2",
            "ticker": p.get("ticker", ""),
            "paired_qty": round(float(p.get("paired_qty") or 0.0), 2),
            "net_yes_inventory": round(float(p.get("net_yes_inventory") or 0.0), 2),
            "realized_spread_usd": round(float(p.get("realized_spread_usd") or 0.0), 4),
            "unrealized_mtm_usd": round(float(p.get("unrealized_mtm_cents") or 0.0) / 100.0, 4),
            "fees_usd": round(float(p.get("fees_usd") or 0.0), 4),
            "net_pnl_usd": round(float(p.get("net_pnl_usd") or 0.0), 4),
            "avg_adverse_drift_cents": round(float(p.get("avg_adverse_drift_cents") or 0.0), 2),
            "fill_count": int(p.get("fill_count") or 0),
        })
    return rows


@router.post("/mm/paper/sync")
async def mm_paper_sync() -> dict[str, Any]:
    """Push paired paper Market-Maker round-trips to GSHEET_WEBHOOK_URL (never logs the URL)."""
    webhook_url = os.getenv("GSHEET_WEBHOOK_URL", "").strip()
    rows = _build_mm_sync_rows(list(_MM_POSITIONS.values()))
    if not rows:
        return {
            "execution_mode": "paper",
            "webhook_configured": webhook_url.startswith(("http://", "https://")),
            "attempted": 0,
            "sent": 0,
            "errors": [],
            "note": "No paired round-trips to sync yet.",
        }
    if not webhook_url.startswith(("http://", "https://")):
        return {
            "execution_mode": "paper",
            "webhook_configured": False,
            "attempted": len(rows),
            "sent": 0,
            "errors": [],
            "rows_preview": rows[:10],
            "note": "GSHEET_WEBHOOK_URL is not configured on this server; returning preview only.",
        }

    sent = 0
    errors: list[str] = []
    client = _get_mm_client()
    if True:
        for row in rows:
            try:
                r = await client.post(webhook_url, json=row, follow_redirects=True)
                if 200 <= r.status_code < 400:
                    sent += 1
                else:
                    errors.append(f"{row['ticker']}: HTTP {r.status_code}")
            except Exception as e:
                errors.append(f"{row['ticker']}: {type(e).__name__}")

    return {
        "execution_mode": "paper",
        "webhook_configured": True,
        "attempted": len(rows),
        "sent": sent,
        "errors": errors,
    }


def _dynamic_half_spread(spread_cents: float) -> float:
    """Clamp resting half-spread to [2.0, 6.0]c scaled at 40% of live spread."""
    return max(2.0, min(6.0, round(float(spread_cents) * 0.4, 1)))


def _settle_position(
    pos: dict[str, Any],
    *,
    exit_yes_cents: float,
    fee_cents: float = 0.0,
) -> dict[str, Any]:
    """Flatten open YES/NO inventory at exit_yes_cents (0-100) and realize P&L."""
    ex = max(0.0, min(100.0, float(exit_yes_cents)))
    realized_delta = 0.0
    closed_yes = float(pos["yes_qty"])
    closed_no = float(pos["no_qty"])
    if closed_yes > 0.0:
        realized_delta += (ex - float(pos["yes_avg_cents"])) * closed_yes
    if closed_no > 0.0:
        realized_delta += ((100.0 - ex) - float(pos["no_avg_cents"])) * closed_no
    realized_delta = round(realized_delta, 4)

    pos["realized_spread_cents"] = round(pos["realized_spread_cents"] + realized_delta, 4)
    pos["fees_cents"] = round(pos["fees_cents"] + float(fee_cents), 4)
    pos["yes_qty"] = 0.0
    pos["no_qty"] = 0.0
    pos["yes_avg_cents"] = 0.0
    pos["no_avg_cents"] = 0.0
    pos["last_mid_cents"] = round(ex, 2)

    return {
        "exit_yes_cents": round(ex, 2),
        "closed_yes_qty": round(closed_yes, 4),
        "closed_no_qty": round(closed_no, 4),
        "realized_delta_cents": round(realized_delta, 2),
        "fee_cents": round(float(fee_cents), 2),
    }


class AutoQuoteRequest(BaseModel):
    series: str = DEFAULT_MM_SERIES
    top_n: int = Field(3, ge=1, le=10)
    size: float = Field(5.0, ge=1.0, le=500.0)
    max_inventory: float = Field(25.0, ge=1.0, le=1000.0)
    min_spread: float = Field(2.0, ge=1.0, le=20.0)
    fallback_series: str | None = Field(None, description="Optional fallback series if primary yields fewer than top_n SAFE candidates")
    fallback_min_spread: float = Field(4.0, ge=1.0, le=20.0)


class PaperCloseRequest(BaseModel):
    ticker: str = Field(..., min_length=3, max_length=80)
    exit_yes_cents: float | None = Field(None, ge=0.0, le=100.0)


@router.post("/mm/paper/auto-quote")
async def mm_paper_auto_quote(req: AutoQuoteRequest) -> dict[str, Any]:
    """Select top SAFE Kalshi v2 single markets (primary first, optional fallback) and post paper quotes."""
    sel = await mm_select_candidates(
        series=req.series,
        min_spread=req.min_spread,
        max_spread=25.0,
        min_volume=50.0,
        min_hours=1.5,
        top_live_check=12,
        limit_per_series=50,
    )
    def _passes_gate(c: dict[str, Any]) -> bool:
        mid = c.get("mid_cents")
        if mid is None:
            mid = c.get("last_price_cents", 50.0)
        mins = c.get("minutes_to_expiry")
        if mins is None and c.get("hours_to_close") is not None:
            mins = float(c["hours_to_close"]) * 60.0
        ok, _ = passes_mm_screener_gate(
            c.get("ticker", ""),
            float(mid),
            mins,
            c.get("yes_taker_pct"),
        )
        return ok

    safe = [c for c in sel.get("candidates", []) if c.get("toxicity_status") == "SAFE" and _passes_gate(c)]
    chosen = list(safe[:req.top_n])
    used_fallback = False

    if len(chosen) < req.top_n and req.fallback_series:
        seen_tks = {c["ticker"] for c in chosen}
        fb_sel = await mm_select_candidates(
            series=req.fallback_series,
            min_spread=req.fallback_min_spread,
            max_spread=25.0,
            min_volume=50.0,
            min_hours=1.5,
            top_live_check=12,
            limit_per_series=50,
        )
        fb_safe = [
            c for c in fb_sel.get("candidates", [])
            if c.get("toxicity_status") == "SAFE" and c.get("ticker") not in seen_tks and _passes_gate(c)
        ]
        if fb_safe:
            used_fallback = True
            need = req.top_n - len(chosen)
            chosen.extend(fb_safe[:need])

    quoted: list[dict[str, Any]] = []
    errors: list[str] = []

    for c in chosen:
        tk = c["ticker"]
        hs = _dynamic_half_spread(c.get("spread_cents", 5.0))
        try:
            res = await mm_paper_quote(PaperQuoteRequest(
                ticker=tk,
                size=req.size,
                half_spread_cents=hs,
                max_inventory=req.max_inventory,
            ))
            q = res["quote_entry"]["quote"]
            quoted.append({
                "ticker": tk,
                "score": c.get("score"),
                "has_maker_fee": res["quote_entry"].get("has_maker_fee"),
                "half_spread_cents": hs,
                "yes_bid_cents": q.get("yes_bid_cents"),
                "no_bid_cents": q.get("no_bid_cents"),
                "net_pair_spread_cents": q.get("net_pair_spread_cents"),
            })
        except Exception as e:
            errors.append(f"{tk}: {type(e).__name__}")

    return {
        "execution_mode": "paper",
        "safe_candidates_found": len(safe),
        "used_fallback": used_fallback,
        "quoted_count": len(quoted),
        "quoted": quoted,
        "errors": errors,
        "desk": _build_desk_snapshot(),
    }


@router.post("/mm/paper/close")
async def mm_paper_close(req: PaperCloseRequest) -> dict[str, Any]:
    """Flatten open paper inventory at live mid (or explicit settlement price) and pull quote."""
    tk = req.ticker.strip().upper()
    pos = _MM_POSITIONS.get(tk)
    if pos is None:
        raise HTTPException(status_code=404, detail=f"No paper position found for {tk}.")

    exit_px = req.exit_yes_cents
    if exit_px is None:
        exit_px = pos.get("last_mid_cents")
    if exit_px is None:
        client = _get_mm_client()
        live = await _fetch_live_book_and_flow(client, tk, depth=5, trades_limit=10)
        exit_px = live["mid_cents"] if live["mid_cents"] is not None else 50.0

    _MM_QUOTES.pop(tk, None)
    _MM_SEEN_TRADES.pop(tk, None)
    detail = _settle_position(pos, exit_yes_cents=float(exit_px), fee_cents=0.0)
    _save_mm_state()
    return {
        "execution_mode": "paper",
        "ticker": tk,
        "closed": detail,
        "position": _position_snapshot(pos),
        "desk": _build_desk_snapshot(),
    }


def _parse_poly_us_bbo(payload: dict[str, Any]) -> tuple[float | None, float | None]:
    """Extract (yes_bid_cents, yes_ask_cents) flexibly from Polymarket US /bbo payload."""
    root = payload.get("bbo") if isinstance(payload.get("bbo"), dict) else payload
    if not isinstance(root, dict):
        return None, None
    raw_bid = root.get("bestBid") or root.get("best_bid") or root.get("bid")
    raw_ask = root.get("bestAsk") or root.get("best_ask") or root.get("ask")
    if isinstance(raw_bid, dict):
        raw_bid = raw_bid.get("price") or raw_bid.get("px")
    if isinstance(raw_ask, dict):
        raw_ask = raw_ask.get("price") or raw_ask.get("px")
    bid_c = _to_cents(raw_bid) if raw_bid is not None else None
    ask_c = _to_cents(raw_ask) if raw_ask is not None else None
    if bid_c is not None and (bid_c <= 0.0 or bid_c >= 100.0):
        bid_c = None
    if ask_c is not None and (ask_c <= 0.0 or ask_c >= 100.0):
        ask_c = None
    return bid_c, ask_c


def _compare_dual_venue_maker(
    *,
    kalshi_yes_bid_cents: float | None,
    kalshi_yes_ask_cents: float | None,
    pm_yes_bid_cents: float | None,
    pm_yes_ask_cents: float | None,
    fee_multiplier: float = 1.0,
    has_maker_fee: bool = False,
) -> dict[str, Any]:
    """Compare resting maker economics on Kalshi v2 vs Polymarket US ($0 maker fee)."""
    k_spread = round(kalshi_yes_ask_cents - kalshi_yes_bid_cents, 2) if (kalshi_yes_bid_cents is not None and kalshi_yes_ask_cents is not None and kalshi_yes_ask_cents > kalshi_yes_bid_cents) else None
    pm_spread = round(pm_yes_ask_cents - pm_yes_bid_cents, 2) if (pm_yes_bid_cents is not None and pm_yes_ask_cents is not None and pm_yes_ask_cents > pm_yes_bid_cents) else None

    k_mid = round((kalshi_yes_bid_cents + kalshi_yes_ask_cents) / 2.0, 2) if k_spread is not None else None
    pm_mid = round((pm_yes_bid_cents + pm_yes_ask_cents) / 2.0, 2) if pm_spread is not None else None

    k_pair_fee = 0.0
    if k_mid is not None:
        p = max(0.01, min(0.99, k_mid / 100.0))
        k_pair_fee = round(
            (_kalshi_maker_fee_scaled(1.0, p, fee_multiplier, has_maker_fee)
             + _kalshi_maker_fee_scaled(1.0, 1.0 - p, fee_multiplier, has_maker_fee)) * 100.0,
            2,
        )

    k_net_spread = round(k_spread - k_pair_fee, 2) if k_spread is not None else None
    pm_maker_mult = _pm_us_maker_fee_mult()
    pm_pair_fee = 0.0
    if pm_mid is not None and pm_maker_mult > 0.0:
        pm_p = max(0.01, min(0.99, pm_mid / 100.0))
        # Symmetric binary pair fee formula when maker fee multiplier > 0
        pm_pair_fee = round(pm_maker_mult * (pm_p * (1.0 - pm_p) + (1.0 - pm_p) * pm_p) * 100.0, 2)
    pm_net_spread = round(pm_spread - pm_pair_fee, 2) if pm_spread is not None else None

    # Cross-venue synthetic resting pair: best YES bid + best NO bid across both venues
    best_yes_bid = None
    best_yes_venue = None
    if kalshi_yes_bid_cents is not None and (pm_yes_bid_cents is None or kalshi_yes_bid_cents >= pm_yes_bid_cents):
        best_yes_bid, best_yes_venue = kalshi_yes_bid_cents, "kalshi_v2"
    elif pm_yes_bid_cents is not None:
        best_yes_bid, best_yes_venue = pm_yes_bid_cents, "polymarket_us"

    k_no_bid = round(100.0 - kalshi_yes_ask_cents, 2) if kalshi_yes_ask_cents is not None else None
    pm_no_bid = round(100.0 - pm_yes_ask_cents, 2) if pm_yes_ask_cents is not None else None
    best_no_bid = None
    best_no_venue = None
    if pm_no_bid is not None and (k_no_bid is None or pm_no_bid >= k_no_bid):
        best_no_bid, best_no_venue = pm_no_bid, "polymarket_us"
    elif k_no_bid is not None:
        best_no_bid, best_no_venue = k_no_bid, "kalshi_v2"

    synthetic_cost = round(best_yes_bid + best_no_bid, 2) if (best_yes_bid is not None and best_no_bid is not None) else None
    synthetic_gross_spread = round(100.0 - synthetic_cost, 2) if synthetic_cost is not None else None

    if k_net_spread is None and pm_net_spread is None:
        preferred = "insufficient_data"
    elif k_net_spread is None:
        preferred = "polymarket_us"
    elif pm_net_spread is None:
        preferred = "kalshi_v2"
    else:
        preferred = "polymarket_us" if pm_net_spread >= k_net_spread else "kalshi_v2"

    return {
        "preferred_maker_venue": preferred,
        "kalshi_v2": {
            "yes_bid_cents": kalshi_yes_bid_cents,
            "yes_ask_cents": kalshi_yes_ask_cents,
            "spread_cents": k_spread,
            "maker_fee_cents_per_pair": k_pair_fee,
            "net_spread_cents": k_net_spread,
        },
        "polymarket_us": {
            "yes_bid_cents": pm_yes_bid_cents,
            "yes_ask_cents": pm_yes_ask_cents,
            "spread_cents": pm_spread,
            "maker_fee_mult": pm_maker_mult,
            "maker_fee_cents_per_pair": pm_pair_fee,
            "net_spread_cents": pm_net_spread,
        },
        "synthetic_cross_venue_pair": {
            "yes_bid_venue": best_yes_venue,
            "yes_bid_cents": best_yes_bid,
            "no_bid_venue": best_no_venue,
            "no_bid_cents": best_no_bid,
            "combined_cost_cents": synthetic_cost,
            "gross_pair_spread_cents": synthetic_gross_spread,
        },
    }


@router.get("/mm/dual-compare")
async def mm_dual_compare(
    kalshi_ticker: str = Query(..., min_length=3),
    pm_slug: str = Query(..., min_length=3),
) -> dict[str, Any]:
    """Compare resting maker economics across Kalshi v2 and Polymarket US for one event."""
    tk = kalshi_ticker.strip().upper()
    slug = pm_slug.strip()

    client = _get_mm_client()
    k_task = _fetch_live_book_and_flow(client, tk, depth=5, trades_limit=20)
    pm_task = client.get(f"https://gateway.polymarket.us/v1/markets/{slug}/bbo")
    k_res, pm_res = await asyncio.gather(k_task, pm_task, return_exceptions=True)

    if isinstance(k_res, Exception):
        raise HTTPException(status_code=404, detail=f"Kalshi market unavailable: {tk}")

    series_ticker = str(k_res["market"].get("series_ticker") or tk.split("-")[0])
    fee_info = await _get_series_fee_info(client, series_ticker)

    pm_bid, pm_ask = (None, None)
    pm_ok = False
    if not isinstance(pm_res, Exception) and pm_res.status_code == 200:
        pm_ok = True
        try:
            pm_bid, pm_ask = _parse_poly_us_bbo(pm_res.json())
        except Exception:
            pm_bid, pm_ask = (None, None)

    cmp_out = _compare_dual_venue_maker(
        kalshi_yes_bid_cents=k_res["yes_bid_cents"],
        kalshi_yes_ask_cents=k_res["yes_ask_cents"],
        pm_yes_bid_cents=pm_bid,
        pm_yes_ask_cents=pm_ask,
        fee_multiplier=float(fee_info.get("fee_multiplier") or 1.0),
        has_maker_fee=bool(fee_info.get("has_maker_fee")),
    )
    return {
        "as_of_ts": int(time.time()),
        "execution_mode": "paper",
        "kalshi_ticker": tk,
        "pm_slug": slug,
        "pm_bbo_ok": pm_ok,
        "kalshi_toxicity_status": k_res["toxicity_status"],
        "kalshi_ofi": k_res["ofi"],
        **cmp_out,
    }


# ---------------------------------------------------------------------------
# v9.20 / v9.24 Reference Feeds (pooled HTTP, parallel fetch, short TTL cache)
# ---------------------------------------------------------------------------
_MM_CLIENT: httpx.AsyncClient | None = None
_MM_LIMITS = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=30.0)


def _get_mm_client() -> httpx.AsyncClient:
    global _MM_CLIENT
    if _MM_CLIENT is None or _MM_CLIENT.is_closed:
        _MM_CLIENT = httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, limits=_MM_LIMITS)
    return _MM_CLIENT


_DVOL_CACHE: tuple[float, dict[str, Any]] | None = None
_DVOL_TTL_S = 30.0
_PERPS_REF_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_PERPS_REF_TTL_S = 15.0


@router.get("/mm/references/crypto-vol")
async def mm_references_crypto_vol() -> dict[str, Any]:
    """Fetch public zero-key Deribit DVOL implied-volatility indices for BTC and ETH in parallel."""
    global _DVOL_CACHE
    now_mono = time.monotonic()
    if _DVOL_CACHE and (now_mono - _DVOL_CACHE[0]) < _DVOL_TTL_S:
        hit = dict(_DVOL_CACHE[1])
        hit["cached"] = True
        return hit

    now_ms = int(time.time() * 1000)
    start_ms = now_ms - 2 * 3600 * 1000
    client = _get_mm_client()

    async def _fetch_dvol(coin: str) -> tuple[str, dict[str, Any]]:
        try:
            r = await client.get(
                "https://www.deribit.com/api/v2/public/get_volatility_index_data",
                params={
                    "currency": coin,
                    "start_timestamp": start_ms,
                    "end_timestamp": now_ms,
                    "resolution": 60,
                },
            )
            r.raise_for_status()
            rows = (r.json().get("result") or {}).get("data") or []
            if rows:
                latest = rows[-1]
                prev = rows[0]
                return coin, {
                    "ok": True,
                    "dvol": round(float(latest[4]), 2),
                    "dvol_2h_ago": round(float(prev[4]), 2),
                    "change_2h_pts": round(float(latest[4]) - float(prev[4]), 2),
                    "ts_ms": int(latest[0]),
                }
            return coin, {"ok": False, "error": "empty_data"}
        except Exception as e:
            return coin, {"ok": False, "error": type(e).__name__}

    out = dict(await asyncio.gather(_fetch_dvol("BTC"), _fetch_dvol("ETH")))
    payload = {
        "as_of_ts": int(time.time()),
        "source": "deribit_public_dvol",
        "key_required": False,
        "cached": False,
        "indices": out,
    }
    _DVOL_CACHE = (now_mono, payload)
    return payload


@router.get("/mm/references/status")
async def mm_references_status() -> dict[str, Any]:
    """Report configuration status (booleans only, never secrets) for v9.20 reference feeds."""
    env_keys = (
        "ODDS_API_KEY",
        "SHARP_API_KEY",
        "FRED_API_KEY",
        "BLS_API_KEY",
        "BEA_API_KEY",
        "GSHEET_WEBHOOK_URL",
    )
    configured = {k: bool(os.getenv(k, "").strip()) for k in env_keys}
    return {
        "as_of_ts": int(time.time()),
        "configured_keys": configured,
        "zero_key_feeds": [
            {"name": "deribit_dvol", "endpoint": "/mm/references/crypto-vol", "scope": "BTC/ETH implied vol"},
            {"name": "hyperliquid_perps_ref", "endpoint": "/crypto/perps-ref", "scope": "Read-only perp funding, OI, premium & 24h vol"},
            {"name": "hyperliquid_stocks_perps_ref", "endpoint": "/stocks/perps-ref", "scope": "Read-only 24/7 HIP-3 (dex=xyz) stock/commodity perps funding, OI, premium & 24h vol"},
            {"name": "kalshi_v2_public", "scope": "Orderbooks, series fee types, recent prints"},
            {"name": "polymarket_us_bbo", "scope": "US binary BBO ($0 straight maker fee)"},
            {"name": "nba_official_injury_pdf", "scope": "NBA official injury & ref assignments"},
            {"name": "nhl_public_api", "scope": "NHL public schedules & box scores"},
        ],
        "pm_us_maker_fee_mult": _pm_us_maker_fee_mult(),
        "maker_fee_policy": {
            "zero_maker_series": ["KXBTCD", "KXBTC15M", "KXETHD", "KXETH15M", "KXSOLD", "KXSOL15M", "KXNCAAWBGAME", "KXMLBTOTAL", "KXMLBSPREAD", "KXMLBHR"],
            "maker_fee_175_series": ["KXNBAGAME", "KXNBASPREAD", "KXNBATOTAL", "KXWNBAGAME", "KXNFLGAME", "KXNFLSPREAD", "KXNHLGAME", "KXNCAAMBGAME", "KXNCAAFGAME", "KXATPMATCH", "KXWTAMATCH", "KXEPLGAME", "KXUCLGAME", "KXMLBGAME"],
            "order_flags": {"post_only": True, "time_in_force": "good_till_canceled", "cancel_order_on_pause": True},
        },
    }


# ---------------------------------------------------------------------------
# v9.22 / v9.23 Read-Only Hyperliquid Perps Reference (zero-key, zero execution)
# ---------------------------------------------------------------------------
DEFAULT_PERP_SYMBOLS = "BTC,ETH,SOL,XRP,DOGE,BNB,HYPE,LINK,AVAX"
DEFAULT_STOCK_PERP_DEX = "xyz"


def _parse_hyperliquid_perps(
    payload: Any,
    symbols: tuple[str, ...] | list[str] | str,
    *,
    sort_by_volume: bool = False,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Parse Hyperliquid metaAndAssetCtxs response into clean read-only signal rows.

    Supports exact symbols, dex-prefixed HIP-3 tickers (e.g. 'xyz:NVDA' matching 'NVDA' or 'xyz:NVDA'),
    and symbols='ALL' sorted by 24h notional volume.
    """
    if not isinstance(payload, list) or len(payload) < 2:
        return []
    meta, ctxs = payload[0], payload[1]
    universe = (meta.get("universe") if isinstance(meta, dict) else None) or []
    if not isinstance(ctxs, list):
        return []

    raw_entries: list[tuple[str, int]] = []
    idx_map: dict[str, int] = {}
    short_map: dict[str, int] = {}
    for i, u in enumerate(universe):
        if isinstance(u, dict) and u.get("name") and not u.get("isDelisted"):
            full_name = str(u["name"]).strip()
            up = full_name.upper()
            idx_map[up] = i
            raw_entries.append((full_name, i))
            if ":" in up:
                short_key = up.split(":", 1)[1]
                if short_key not in short_map:
                    short_map[short_key] = i

    if isinstance(symbols, str) and symbols.strip().upper() == "ALL":
        targets = raw_entries
        sort_by_volume = True
    else:
        wanted = (
            [s.strip().upper() for s in symbols.split(",") if s.strip()]
            if isinstance(symbols, str)
            else [s.strip().upper() for s in symbols if s.strip()]
        )
        targets = []
        for sym in wanted:
            i = idx_map.get(sym)
            if i is None:
                i = short_map.get(sym)
            if i is not None and i < len(universe) and isinstance(universe[i], dict):
                targets.append((str(universe[i].get("name") or sym).strip(), i))

    rows: list[dict[str, Any]] = []
    for full_name, i in targets:
        if i >= len(ctxs) or not isinstance(ctxs[i], dict):
            continue
        c = ctxs[i]
        try:
            mark_px = float(c.get("markPx") or 0.0)
            oracle_px = float(c.get("oraclePx") or 0.0)
            prev_day_px = float(c.get("prevDayPx") or 0.0)
            funding_hr = float(c.get("funding") or 0.0)
            oi_coins = float(c.get("openInterest") or 0.0)
            vol_24h = float(c.get("dayNtlVlm") or 0.0)
            premium = float(c["premium"]) if c.get("premium") is not None else (
                (mark_px - oracle_px) / oracle_px if oracle_px > 0 else 0.0
            )
        except (TypeError, ValueError):
            continue
        if mark_px <= 0.0:
            continue
        chg_24h_pct = ((mark_px - prev_day_px) / prev_day_px * 100.0) if prev_day_px > 0 else 0.0
        # Hyperliquid funding is hourly -> annualize with 24 * 365
        funding_apr_pct = funding_hr * 24.0 * 365.0 * 100.0
        oi_usd = oi_coins * mark_px
        bias = (
            "LONG_CROWDED" if funding_apr_pct >= 20.0
            else ("SHORT_CROWDED" if funding_apr_pct <= -5.0 else "NEUTRAL")
        )
        display_sym = full_name.split(":", 1)[1].upper() if ":" in full_name else full_name.upper()
        rows.append({
            "symbol": display_sym,
            "raw_symbol": full_name,
            "mark_px": round(mark_px, 6 if mark_px < 1 else (4 if mark_px < 100 else 2)),
            "oracle_px": round(oracle_px, 6 if oracle_px < 1 else (4 if oracle_px < 100 else 2)),
            "change_24h_pct": round(chg_24h_pct, 2),
            "funding_1h_pct": round(funding_hr * 100.0, 5),
            "funding_apr_pct": round(funding_apr_pct, 2),
            "premium_bps": round(premium * 10000.0, 2),
            "open_interest_usd": round(oi_usd, 0),
            "volume_24h_usd": round(vol_24h, 0),
            "crowd_signal": bias,
        })
    if sort_by_volume:
        rows.sort(key=lambda r: r["volume_24h_usd"], reverse=True)
    if limit is not None and limit > 0:
        rows = rows[:limit]
    return rows


@router.get("/crypto/perps-ref")
async def crypto_perps_ref(
    symbols: str = Query(DEFAULT_PERP_SYMBOLS, description="Comma-separated perp symbols"),
) -> dict[str, Any]:
    """Read-only Hyperliquid perpetuals funding/OI/premium reference signal (pooled + 15s cached)."""
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    ck = f"crypto|{','.join(sym_list)}"
    now_mono = time.monotonic()
    cached = _PERPS_REF_CACHE.get(ck)
    if cached and (now_mono - cached[0]) < _PERPS_REF_TTL_S:
        hit = dict(cached[1])
        hit["cached"] = True
        return hit

    r = await _get_mm_client().post(
        "https://api.hyperliquid.xyz/info",
        json={"type": "metaAndAssetCtxs"},
    )
    r.raise_for_status()
    rows = _parse_hyperliquid_perps(r.json(), sym_list)
    out = {
        "as_of_ts": int(time.time()),
        "source": "hyperliquid_public_info",
        "execution_mode": "read_only_reference",
        "key_required": False,
        "cached": False,
        "count": len(rows),
        "perps": rows,
    }
    _PERPS_REF_CACHE[ck] = (now_mono, out)
    return out


@router.get("/stocks/perps-ref")
async def stocks_perps_ref(
    symbols: str = Query("ALL", description="Comma-separated tickers or ALL (sorted by 24h vol)"),
    dex: str = Query(DEFAULT_STOCK_PERP_DEX, description="Hyperliquid HIP-3 builder dex name (default: xyz)"),
    limit: int = Query(20, ge=1, le=50, description="Max rows when returning ALL"),
) -> dict[str, Any]:
    """Read-only Hyperliquid HIP-3 24/7 stock/commodity perps reference signal (pooled + 15s cached)."""
    dex_clean = dex.strip().lower() or DEFAULT_STOCK_PERP_DEX
    is_all = symbols.strip().upper() == "ALL"
    ck = f"stocks|{dex_clean}|{'ALL' if is_all else symbols.strip().upper()}|{limit if is_all else 0}"
    now_mono = time.monotonic()
    cached = _PERPS_REF_CACHE.get(ck)
    if cached and (now_mono - cached[0]) < _PERPS_REF_TTL_S:
        hit = dict(cached[1])
        hit["cached"] = True
        return hit

    r = await _get_mm_client().post(
        "https://api.hyperliquid.xyz/info",
        json={"type": "metaAndAssetCtxs", "dex": dex_clean},
    )
    r.raise_for_status()
    rows = _parse_hyperliquid_perps(
        r.json(),
        "ALL" if is_all else [s.strip().upper() for s in symbols.split(",") if s.strip()],
        sort_by_volume=is_all,
        limit=limit if is_all else None,
    )
    out = {
        "as_of_ts": int(time.time()),
        "source": "hyperliquid_hip3_public_info",
        "dex": dex_clean,
        "execution_mode": "read_only_reference",
        "key_required": False,
        "cached": False,
        "count": len(rows),
        "perps": rows,
    }
    _PERPS_REF_CACHE[ck] = (now_mono, out)
    return out
