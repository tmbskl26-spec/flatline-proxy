from mm_guards import clamp_fill_qty, passes_mm_screener_gate


def test_burst_fills_cannot_breach_max_inventory():
    pos = {"yes_qty": 0.0, "no_qty": 0.0}
    total = 0.0
    for _ in range(15):
        qty = clamp_fill_qty(raw_fill_qty=5.0, quote_size=5.0, pos=pos, side="NO", max_inventory=25.0)
        pos["no_qty"] += qty
        total += qty
    assert total == 25.0
    assert pos["no_qty"] == 25.0


def test_screener_blocks_combos_tails_expiry_and_skew():
    assert passes_mm_screener_gate("KXMVECROSSCATEGORY-S2026ABC", 50.0, 60.0) == (False, "excluded_combo_parlay")
    assert passes_mm_screener_gate("KXNCAAFGAME-26DEC24WYOTULN-WYO", 98.0, 120.0)[0] is False
    assert passes_mm_screener_gate("KXBTC15M-26DEC241730-30", 44.0, 3.5)[0] is False
    assert passes_mm_screener_gate("KXNEAR15M-26DEC241730-30", 49.0, 14.0, yes_taker_pct=94.0)[0] is False
    assert passes_mm_screener_gate("KXBTC15M-26DEC241730-30", 44.0, 14.0, yes_taker_pct=68.0) == (True, None)
