EXCLUDED_TICKER_PREFIXES = ("KXMVECROSSCATEGORY",)


def remaining_inventory_headroom(pos: dict, side: str, max_inventory: float) -> float:
    """How many contracts can still be filled on `side` ('YES' or 'NO') without breaching cap."""
    yes_qty = float(pos.get("yes_qty", 0.0))
    no_qty = float(pos.get("no_qty", 0.0))
    net_yes = yes_qty - no_qty
    if side.upper() == "YES":
        return max(0.0, float(max_inventory) - net_yes)
    return max(0.0, float(max_inventory) + net_yes)


def clamp_fill_qty(raw_fill_qty: float, quote_size: float, pos: dict, side: str, max_inventory: float) -> float:
    """Clamp a single print's strict fill to both resting quote size and remaining inventory headroom."""
    headroom = remaining_inventory_headroom(pos, side, max_inventory)
    if headroom <= 1e-9:
        return 0.0
    return round(min(float(raw_fill_qty), float(quote_size), headroom), 2)


def passes_mm_screener_gate(
    ticker: str,
    mid_cents: float,
    minutes_to_expiry: float | None,
    yes_taker_pct: float | None = None,
    *,
    min_price_cents: float = 10.0,
    max_price_cents: float = 90.0,
    min_minutes_to_expiry: float = 5.0,
    max_taker_skew_pct: float = 80.0,
    taker_5m_usd: float | None = None,
    min_skew_volume_usd: float = 50.0,
) -> tuple[bool, str | None]:
    """Return (allowed, reject_reason) using Kalshi Pro screener guardrails."""
    t = (ticker or "").upper()
    if t.startswith(EXCLUDED_TICKER_PREFIXES):
        return False, "excluded_combo_parlay"
    if mid_cents < min_price_cents or mid_cents > max_price_cents:
        return False, f"tail_price_{mid_cents:.2f}c"
    if minutes_to_expiry is not None and minutes_to_expiry < min_minutes_to_expiry:
        return False, f"near_expiry_{minutes_to_expiry:.1f}m"
    has_vol = taker_5m_usd is None or float(taker_5m_usd) >= float(min_skew_volume_usd)
    if has_vol and yes_taker_pct is not None and (
        yes_taker_pct > max_taker_skew_pct or yes_taker_pct < (100.0 - max_taker_skew_pct)
    ):
        return False, f"taker_skew_{yes_taker_pct:.1f}%"
    return True, None


def compute_taker_skew_from_trades(trades: list[dict], lookback_sec: int = 300, now_ts: float | None = None) -> dict:
    """Compute Kalshi Pro-style 5m rolling taker volume & YES taker % from a trade stream."""
    import time
    now = float(now_ts if now_ts is not None else time.time())
    cutoff = now - float(lookback_sec)

    yes_vol = 0.0
    no_vol = 0.0
    notional_usd = 0.0

    for t in trades:
        ts = t.get("ts") or t.get("created_ts")
        if ts is not None and float(ts) < cutoff:
            continue
        raw_sz = t.get("count_fp") if t.get("count_fp") is not None else t.get("count", 0.0)
        try:
            sz = float(raw_sz or 0.0)
        except (TypeError, ValueError):
            continue
        if sz <= 0.0:
            continue

        px_dollars = t.get("yes_price_dollars")
        if px_dollars is None and t.get("yes_price") is not None:
            px_dollars = float(t["yes_price"]) / 100.0
        px = float(px_dollars) if px_dollars is not None else 0.5
        notional_usd += sz * px

        side = str(t.get("taker_side", "")).lower()
        if side == "yes":
            yes_vol += sz
        elif side == "no":
            no_vol += sz

    total = yes_vol + no_vol
    yes_taker_pct = round((yes_vol / total) * 100.0, 1) if total > 0.0 else None
    return {
        "taker_5m_contracts": round(total, 2),
        "taker_5m_usd": round(notional_usd, 2),
        "yes_taker_pct": yes_taker_pct,
    }


def subcent_spread_cents(yes_bid_dollars: float, yes_ask_dollars: float) -> float:
    """Preserve Kalshi Pro sub-cent tick precision (e.g., 0.1c spreads on KXBTC15M)."""
    return round(max(0.0, float(yes_ask_dollars) - float(yes_bid_dollars)) * 100.0, 2)
