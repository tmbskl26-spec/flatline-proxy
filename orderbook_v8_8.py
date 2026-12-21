"""
FlatLine Pro v8.8 — Live Top-5 Kalshi Orderbook & Imbalance Scanner
Zero-key public Kalshi v2 orderbook endpoint with exact YES/NO depth,
spread, midpoint, and orderbook imbalance ratio for maker/dip execution.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["flatline-v8-8-orderbook"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.8"}


def _parse_levels(raw: Any) -> list[dict[str, float]]:
    """Parse Kalshi v2 orderbook levels: [[price_cents_or_dollars, qty], ...]."""
    out: list[dict[str, float]] = []
    for item in (raw or []):
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        raw_px = float(item[0])
        qty = float(item[1])
        # Handle either dollar strings (<=1.0) or cent ints (>1.0)
        cents = round(raw_px * 100.0, 2) if raw_px <= 1.0 else round(raw_px, 2)
        if qty > 0:
            out.append({
                "price_cents": cents,
                "qty": round(qty, 2),
                "notional_usd": round((cents / 100.0) * qty, 2),
            })
    out.sort(key=lambda x: x["price_cents"], reverse=True)
    return out


@router.get("/book/kalshi/{ticker}")
async def kalshi_top_orderbook(
    ticker: str,
    depth: int = Query(5, ge=1, le=20),
) -> dict[str, Any]:
    """
    Live top-N Kalshi v2 orderbook snapshot for a single ticker.
    Returns best YES/NO bids, implied YES ask, spread, depth notional, and imbalance.
    """
    tk = ticker.strip().upper()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        resp = await client.get(f"{KALSHI_BASE}/markets/{tk}/orderbook", params={"depth": depth})
    if resp.status_code != 200:
        raise HTTPException(status_code=502 if resp.status_code >= 500 else resp.status_code, detail=f"Kalshi orderbook HTTP {resp.status_code}")

    j = resp.json()
    ob = j.get("orderbook_fp") or j.get("orderbook") or {}
    yes_levels = _parse_levels(ob.get("yes_dollars") or ob.get("yes"))[:depth]
    no_levels = _parse_levels(ob.get("no_dollars") or ob.get("no"))[:depth]

    best_yes_bid = yes_levels[0]["price_cents"] if yes_levels else None
    best_no_bid = no_levels[0]["price_cents"] if no_levels else None
    implied_yes_ask = round(100.0 - best_no_bid, 2) if best_no_bid is not None else None
    spread_c = (
        round(implied_yes_ask - best_yes_bid, 2)
        if (implied_yes_ask is not None and best_yes_bid is not None)
        else None
    )
    mid_c = (
        round((implied_yes_ask + best_yes_bid) / 2.0, 2)
        if (implied_yes_ask is not None and best_yes_bid is not None)
        else None
    )

    yes_qty_total = round(sum(x["qty"] for x in yes_levels), 2)
    no_qty_total = round(sum(x["qty"] for x in no_levels), 2)
    tot_qty = yes_qty_total + no_qty_total
    # Imbalance > 0 => more resting YES bid support; < 0 => more resting NO bid pressure
    imbalance = round((yes_qty_total - no_qty_total) / tot_qty, 3) if tot_qty > 0 else 0.0

    return {
        "ticker": tk,
        "depth": depth,
        "best_yes_bid_cents": best_yes_bid,
        "implied_yes_ask_cents": implied_yes_ask,
        "spread_cents": spread_c,
        "midpoint_cents": mid_c,
        "yes_depth_qty": yes_qty_total,
        "no_depth_qty": no_qty_total,
        "yes_notional_usd": round(sum(x["notional_usd"] for x in yes_levels), 2),
        "no_notional_usd": round(sum(x["notional_usd"] for x in no_levels), 2),
        "imbalance": imbalance,
        "pressure": "YES_HEAVY" if imbalance >= 0.2 else ("NO_HEAVY" if imbalance <= -0.2 else "BALANCED"),
        "yes_bids": yes_levels,
        "no_bids": no_levels,
        "timestamp": int(time.time()),
    }
