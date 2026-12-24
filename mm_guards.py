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
) -> tuple[bool, str | None]:
    """Return (allowed, reject_reason) using Kalshi Pro screener guardrails."""
    t = (ticker or "").upper()
    if t.startswith(EXCLUDED_TICKER_PREFIXES):
        return False, "excluded_combo_parlay"
    if mid_cents < min_price_cents or mid_cents > max_price_cents:
        return False, f"tail_price_{mid_cents:.2f}c"
    if minutes_to_expiry is not None and minutes_to_expiry < min_minutes_to_expiry:
        return False, f"near_expiry_{minutes_to_expiry:.1f}m"
    if yes_taker_pct is not None and (
        yes_taker_pct > max_taker_skew_pct or yes_taker_pct < (100.0 - max_taker_skew_pct)
    ):
        return False, f"taker_skew_{yes_taker_pct:.1f}%"
    return True, None
