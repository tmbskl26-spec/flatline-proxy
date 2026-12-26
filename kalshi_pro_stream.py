from __future__ import annotations

import time
from collections import deque
from typing import Any

from mm_guards import (
    compute_taker_skew_from_trades,
    passes_mm_screener_gate,
    subcent_spread_cents,
)


def _to_float(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


class KalshiProStreamState:
    """In-memory ring buffer for Kalshi Pro v2 WebSocket feeds (sub-cent precision)."""

    def __init__(self, lookback_sec: int = 300, max_trades_per_ticker: int = 2000) -> None:
        self.lookback_sec = int(lookback_sec)
        self.max_trades_per_ticker = int(max_trades_per_ticker)
        self.tickers: dict[str, dict[str, Any]] = {}
        self.trades: dict[str, deque[dict[str, Any]]] = {}
        self.yes_books: dict[str, dict[float, float]] = {}
        self.no_books: dict[str, dict[float, float]] = {}

    def _prune_trades(self, ticker: str, now_ts: float) -> deque[dict[str, Any]]:
        dq = self.trades.setdefault(ticker, deque(maxlen=self.max_trades_per_ticker))
        cutoff = now_ts - float(self.lookback_sec)
        while dq and float(dq[0].get("ts", 0.0)) < cutoff:
            dq.popleft()
        return dq

    def ingest_message(self, msg: dict[str, Any], now_ts: float | None = None) -> str | None:
        """Process one Kalshi v2 WebSocket envelope and return updated ticker (if any)."""
        now = float(now_ts if now_ts is not None else time.time())
        mtype = str(msg.get("type", "")).lower()
        body = msg.get("msg") if isinstance(msg.get("msg"), dict) else msg
        ticker = str(body.get("market_ticker") or body.get("ticker") or "").strip()
        if not ticker:
            return None

        if mtype == "ticker":
            yes_bid = _to_float(body.get("yes_bid_dollars"))
            if yes_bid is None and body.get("yes_bid") is not None:
                yes_bid = float(body["yes_bid"]) / 100.0
            yes_ask = _to_float(body.get("yes_ask_dollars"))
            if yes_ask is None and body.get("yes_ask") is not None:
                yes_ask = float(body["yes_ask"]) / 100.0
            last_px = _to_float(body.get("price_dollars") or body.get("last_price_dollars"))
            if last_px is None and body.get("price") is not None:
                last_px = float(body["price"]) / 100.0
            self.tickers[ticker] = {
                "yes_bid_dollars": yes_bid,
                "yes_ask_dollars": yes_ask,
                "last_price_dollars": last_px,
                "volume_24h": _to_float(body.get("volume_24h") or body.get("volume"), 0.0),
                "open_interest": _to_float(body.get("open_interest"), 0.0),
                "minutes_to_expiry": _to_float(body.get("minutes_to_expiry")),
                "updated_ts": now,
            }
            return ticker

        if mtype == "trade":
            px = _to_float(body.get("yes_price_dollars"))
            if px is None and body.get("yes_price") is not None:
                px = float(body["yes_price"]) / 100.0
            sz = _to_float(body.get("count_fp") if body.get("count_fp") is not None else body.get("count"), 0.0) or 0.0
            ts = _to_float(body.get("ts") or body.get("created_ts"), now) or now
            dq = self._prune_trades(ticker, now)
            dq.append({
                "ts": ts,
                "count_fp": sz,
                "yes_price_dollars": px if px is not None else 0.5,
                "taker_side": str(body.get("taker_side", "")).lower(),
            })
            return ticker

        if mtype == "orderbook_snapshot":
            self.yes_books[ticker] = self._parse_book_levels(body.get("yes_dollars") or body.get("yes") or [])
            self.no_books[ticker] = self._parse_book_levels(body.get("no_dollars") or body.get("no") or [])
            return ticker

        if mtype == "orderbook_delta":
            side = str(body.get("side", "")).lower()
            book = self.yes_books.setdefault(ticker, {}) if side == "yes" else self.no_books.setdefault(ticker, {})
            px = _to_float(body.get("price_dollars"))
            if px is None and body.get("price") is not None:
                px = float(body["price"]) / 100.0
            delta = _to_float(body.get("delta_fp") if body.get("delta_fp") is not None else body.get("delta"), 0.0) or 0.0
            if px is not None:
                new_sz = round(book.get(px, 0.0) + delta, 4)
                if new_sz <= 0.0:
                    book.pop(px, None)
                else:
                    book[px] = new_sz
            return ticker

        return None

    @staticmethod
    def _parse_book_levels(levels: list[Any]) -> dict[float, float]:
        out: dict[float, float] = {}
        for lv in levels:
            if not isinstance(lv, (list, tuple)) or len(lv) < 2:
                continue
            px = _to_float(lv[0])
            sz = _to_float(lv[1], 0.0) or 0.0
            if px is None or sz <= 0.0:
                continue
            # Normalize cent integers (e.g., 44 -> 0.44) while keeping dollar floats (0.914) untouched
            if px > 1.0:
                px = px / 100.0
            out[round(px, 4)] = sz
        return out

    def snapshot(self, ticker: str, now_ts: float | None = None) -> dict[str, Any]:
        """Return Kalshi Pro screener row + mm_guards decision for one ticker."""
        now = float(now_ts if now_ts is not None else time.time())
        tinfo = self.tickers.get(ticker, {})
        yes_bid = tinfo.get("yes_bid_dollars")
        yes_ask = tinfo.get("yes_ask_dollars")

        yes_top_sz = 0.0
        no_top_sz = 0.0
        yb_book = self.yes_books.get(ticker, {})
        nb_book = self.no_books.get(ticker, {})
        if yb_book:
            best_y = max(yb_book)
            yes_bid = best_y
            yes_top_sz = round(yb_book[best_y] * best_y, 2)
        if nb_book:
            best_n = max(nb_book)
            yes_ask = round(1.0 - best_n, 4)
            no_top_sz = round(nb_book[best_n] * best_n, 2)

        spread_c = subcent_spread_cents(yes_bid, yes_ask) if (yes_bid is not None and yes_ask is not None) else None
        mid_c = (
            round(((yes_bid + yes_ask) / 2.0) * 100.0, 2)
            if (yes_bid is not None and yes_ask is not None)
            else (round(tinfo["last_price_dollars"] * 100.0, 2) if tinfo.get("last_price_dollars") is not None else 50.0)
        )

        dq = self._prune_trades(ticker, now)
        flow = compute_taker_skew_from_trades(list(dq), lookback_sec=self.lookback_sec, now_ts=now)
        mins = tinfo.get("minutes_to_expiry")
        allowed, reason = passes_mm_screener_gate(ticker, mid_c, mins, flow["yes_taker_pct"], taker_5m_usd=flow["taker_5m_usd"])

        return {
            "ticker": ticker,
            "yes_bid_dollars": yes_bid,
            "yes_ask_dollars": yes_ask,
            "mid_cents": mid_c,
            "spread_cents": spread_c,
            "yes_size_usd": yes_top_sz,
            "no_size_usd": no_top_sz,
            "taker_5m_contracts": flow["taker_5m_contracts"],
            "taker_5m_usd": flow["taker_5m_usd"],
            "yes_taker_pct": flow["yes_taker_pct"],
            "minutes_to_expiry": mins,
            "allowed_for_mm": allowed,
            "reject_reason": reason,
        }
