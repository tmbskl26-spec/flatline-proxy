import unittest
from kalshi_pro_stream import KalshiProStreamState


class TestKalshiProStream(unittest.TestCase):
    def test_subcent_orderbook_and_5m_taker_flow(self):
        st = KalshiProStreamState(lookback_sec=300)
        st.ingest_message(
            {
                "type": "ticker",
                "msg": {
                    "market_ticker": "KXBTC15M-26DEC241830-30",
                    "yes_bid_dollars": 0.431,
                    "yes_ask_dollars": 0.432,
                    "minutes_to_expiry": 14.0,
                },
            },
            now_ts=1000,
        )
        st.ingest_message(
            {
                "type": "orderbook_snapshot",
                "msg": {
                    "market_ticker": "KXBTC15M-26DEC241830-30",
                    "yes_dollars": [[0.431, 1000.0]],
                    "no_dollars": [[0.568, 500.0]],
                },
            },
            now_ts=1000,
        )
        st.ingest_message(
            {
                "type": "orderbook_delta",
                "msg": {
                    "market_ticker": "KXBTC15M-26DEC241830-30",
                    "side": "yes",
                    "price_dollars": 0.431,
                    "delta_fp": 200.0,
                },
            },
            now_ts=1005,
        )
        st.ingest_message(
            {
                "type": "trade",
                "msg": {
                    "market_ticker": "KXBTC15M-26DEC241830-30",
                    "count_fp": 60.0,
                    "yes_price_dollars": 0.432,
                    "taker_side": "yes",
                    "ts": 1006,
                },
            },
            now_ts=1006,
        )
        st.ingest_message(
            {
                "type": "trade",
                "msg": {
                    "market_ticker": "KXBTC15M-26DEC241830-30",
                    "count_fp": 40.0,
                    "yes_price_dollars": 0.431,
                    "taker_side": "no",
                    "ts": 1007,
                },
            },
            now_ts=1007,
        )
        snap = st.snapshot("KXBTC15M-26DEC241830-30", now_ts=1010)
        self.assertEqual(snap["spread_cents"], 0.1)
        self.assertEqual(snap["yes_taker_pct"], 60.0)
        self.assertEqual(snap["taker_5m_contracts"], 100.0)
        self.assertTrue(snap["allowed_for_mm"])
        self.assertEqual(snap["yes_size_usd"], round(1200.0 * 0.431, 2))


if __name__ == "__main__":
    unittest.main()
