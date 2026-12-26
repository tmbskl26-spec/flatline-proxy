import unittest
from mm_guards import (
    clamp_fill_qty,
    compute_taker_skew_from_trades,
    passes_mm_screener_gate,
    subcent_spread_cents,
)


class TestMmGuards(unittest.TestCase):
    def test_burst_fills_cannot_breach_max_inventory(self):
        pos = {"yes_qty": 0.0, "no_qty": 0.0}
        total = 0.0
        for _ in range(15):
            qty = clamp_fill_qty(raw_fill_qty=5.0, quote_size=5.0, pos=pos, side="NO", max_inventory=25.0)
            pos["no_qty"] += qty
            total += qty
        self.assertEqual(total, 25.0)
        self.assertEqual(pos["no_qty"], 25.0)

    def test_screener_blocks_combos_tails_expiry_and_skew(self):
        self.assertEqual(
            passes_mm_screener_gate("KXMVECROSSCATEGORY-S2026ABC", 50.0, 60.0),
            (False, "excluded_combo_parlay"),
        )
        self.assertFalse(passes_mm_screener_gate("KXNCAAFGAME-26DEC24WYOTULN-WYO", 98.0, 120.0)[0])
        self.assertFalse(passes_mm_screener_gate("KXBTC15M-26DEC241815-15", 91.2, 4.0)[0])
        self.assertFalse(passes_mm_screener_gate("KXNEAR15M-26DEC241730-30", 49.0, 14.0, yes_taker_pct=94.0, taker_5m_usd=100.0)[0])
        self.assertTrue(passes_mm_screener_gate("KXNEAR15M-26DEC241730-30", 49.0, 14.0, yes_taker_pct=100.0, taker_5m_usd=20.0)[0])
        self.assertEqual(
            passes_mm_screener_gate("KXBTC15M-26DEC241730-30", 44.0, 14.0, yes_taker_pct=68.0),
            (True, None),
        )

    def test_taker_skew_and_subcent_spread(self):
        trades = [
            {"ts": 1000, "count_fp": "47", "yes_price_dollars": 0.912, "taker_side": "yes"},
            {"ts": 1010, "count_fp": "53", "yes_price_dollars": 0.912, "taker_side": "no"},
            {"ts": 100, "count_fp": "999", "yes_price_dollars": 0.50, "taker_side": "yes"},  # outside 5m window
        ]
        res = compute_taker_skew_from_trades(trades, lookback_sec=300, now_ts=1020)
        self.assertEqual(res["taker_5m_contracts"], 100.0)
        self.assertEqual(res["yes_taker_pct"], 47.0)
        self.assertEqual(subcent_spread_cents(0.914, 0.915), 0.1)


if __name__ == "__main__":
    unittest.main()
