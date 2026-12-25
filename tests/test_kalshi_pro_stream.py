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


class TestKalshiProRouter(unittest.TestCase):
    def test_ingest_and_screener_roundtrip(self):
        import asyncio
        import kalshi_pro_router as kpr

        kpr._STREAM_STATE = kpr.KalshiProStreamState(lookback_sec=300)
        kpr._STREAM_META["messages_ingested"] = 0
        kpr._STREAM_META["last_ingest_ts"] = None

        res = asyncio.run(
            kpr.mm_pro_ingest({
                "messages": [
                    {
                        "type": "ticker",
                        "msg": {
                            "market_ticker": "KXBTC15M-26DEC241915-15",
                            "yes_bid_dollars": 0.511,
                            "yes_ask_dollars": 0.512,
                            "minutes_to_expiry": 12.0,
                        },
                    },
                    {
                        "type": "trade",
                        "msg": {
                            "market_ticker": "KXBTC15M-26DEC241915-15",
                            "count_fp": 50.0,
                            "yes_price_dollars": 0.512,
                            "taker_side": "yes",
                        },
                    },
                    {
                        "type": "trade",
                        "msg": {
                            "market_ticker": "KXBTC15M-26DEC241915-15",
                            "count_fp": 40.0,
                            "yes_price_dollars": 0.511,
                            "taker_side": "no",
                        },
                    },
                ]
            })
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["ingested"], 3)

        scr = asyncio.run(kpr.mm_pro_screener(only_allowed=True, limit=10))
        self.assertEqual(scr["returned"], 1)
        self.assertEqual(scr["rows"][0]["spread_cents"], 0.1)


class TestKalshiProRelay(unittest.TestCase):
    def test_subscribe_payload(self):
        from kalshi_pro_relay import build_subscribe_payload

        p = build_subscribe_payload(["kxbtc15m-26dec241930-30", " "], channels=["ticker", "trade"])
        self.assertEqual(p["cmd"], "subscribe")
        self.assertEqual(p["params"]["market_tickers"], ["KXBTC15M-26DEC241930-30"])
        self.assertEqual(p["params"]["channels"], ["ticker", "trade"])


    def test_minutes_to_expiry_from_iso(self):
        from kalshi_pro_relay import minutes_to_expiry_from_iso, _normalize_book_levels

        self.assertEqual(minutes_to_expiry_from_iso("2026-12-25T01:00:00Z", now_ts=1798159200.0), 20.0)
        self.assertIsNone(minutes_to_expiry_from_iso(None))
        self.assertEqual(_normalize_book_levels([[59, "100"], [0.45, 50]]), [[0.59, 100.0], [0.45, 50.0]])


    def test_scalp_preview_from_stream(self):
        import asyncio
        import kalshi_pro_router as kpr

        kpr._STREAM_STATE = kpr.KalshiProStreamState(lookback_sec=300)
        kpr._STREAM_META["messages_ingested"] = 0
        kpr._STREAM_META["last_ingest_ts"] = None
        asyncio.run(
            kpr.mm_pro_ingest({
                "messages": [
                    {
                        "type": "ticker",
                        "msg": {
                            "market_ticker": "KXNHLGAME-26DEC26TBFLA-TB",
                            "yes_bid_dollars": 0.46,
                            "yes_ask_dollars": 0.47,
                            "minutes_to_expiry": 120.0,
                        },
                    }
                ]
            })
        )
        prev = asyncio.run(kpr.mm_pro_scalp_preview(edge_cents=4.0, only_allowed=True, limit=10))
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["returned"], 1)
        self.assertEqual(prev["rows"][0]["scalp_status"], "paper_approved")
        self.assertEqual(prev["rows"][0]["entry_limit"], 0.46)


    def test_ws_read_only_channels_and_signing(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from kalshi_pro_relay import build_kalshi_ws_headers, build_subscribe_payload

        with self.assertRaises(ValueError):
            build_subscribe_payload(["KXBTC15M-26DEC241930-30"], channels=["ticker", "fill"])

        priv = ed25519.Ed25519PrivateKey.generate()
        pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        hdrs = build_kalshi_ws_headers("demo-key-id", pem, timestamp_ms=1700000000000)
        self.assertEqual(hdrs["KALSHI-ACCESS-KEY"], "demo-key-id")
        self.assertEqual(hdrs["KALSHI-ACCESS-TIMESTAMP"], "1700000000000")
        self.assertTrue(len(hdrs["KALSHI-ACCESS-SIGNATURE"]) > 20)
