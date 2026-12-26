import unittest

import kalshi_pro_router as kpr
import relay_runner


class TestSportFocus(unittest.TestCase):
    def test_relay_caps_prioritize_nba_nfl_nhl_and_limit_soccer(self):
        caps = relay_runner.active_series_caps()
        self.assertEqual(caps["KXNBAGAME"], 12)
        self.assertEqual(caps["KXNFLGAME"], 12)
        self.assertEqual(caps["KXNHLGAME"], 8)
        soccer_total = sum(
            caps[k]
            for k in (
                "KXEPLGAME", "KXUCLGAME", "KXLALIGAGAME",
                "KXSERIEAGAME", "KXBUNDESLIGAGAME", "KXLIGUE1GAME", "KXMLSGAME",
            )
            if k in caps
        )
        self.assertLessEqual(soccer_total, 9)
        self.assertNotIn("KXATPMATCH", caps)
        self.assertNotIn("KXWNBAGAME", caps)

    def test_sport_priority_order_puts_nba_nfl_nhl_before_soccer(self):
        self.assertLess(kpr.SPORT_PRIORITY["nba"], kpr.SPORT_PRIORITY["nfl"])
        self.assertLess(kpr.SPORT_PRIORITY["nfl"], kpr.SPORT_PRIORITY["nhl"])
        self.assertLess(kpr.SPORT_PRIORITY["nhl"], kpr.SPORT_PRIORITY["soccer"])

    def test_parse_sports_filter(self):
        self.assertEqual(kpr._parse_sports_filter("NBA, nfl "), {"nba", "nfl"})
        self.assertIsNone(kpr._parse_sports_filter(""))
        self.assertIsNone(kpr._parse_sports_filter(None))


if __name__ == "__main__":
    unittest.main()
