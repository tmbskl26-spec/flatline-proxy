import unittest
from fair_value_research import (
    InjuryContext,
    WeatherInput,
    devig_multiplicative,
    run_matchup_monte_carlo,
    sharp_consensus_from_odds,
)


class TestFairValueResearch(unittest.TestCase):
    def test_devig_removes_vig_proportionally(self):
        p_home, p_away = devig_multiplicative(0.55, 0.50)
        self.assertAlmostEqual(p_home + p_away, 1.0, places=5)
        self.assertGreater(p_home, p_away)

    def test_sharp_consensus_from_odds_rows(self):
        rows = [
            {
                "sportsbook": "fanduel",
                "market_type": "moneyline",
                "home_team": "Dallas Mavericks",
                "away_team": "Phoenix Suns",
                "selection": "Dallas Mavericks",
                "odds_probability": 0.64,
            },
            {
                "sportsbook": "fanduel",
                "market_type": "moneyline",
                "home_team": "Dallas Mavericks",
                "away_team": "Phoenix Suns",
                "selection": "Phoenix Suns",
                "odds_probability": 0.40,
            },
        ]
        res = sharp_consensus_from_odds(
            rows,
            home_team="Dallas Mavericks",
            away_team="Phoenix Suns",
            target_team="Dallas Mavericks",
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["books_used"], 1)
        self.assertAlmostEqual(res["sharp_prob"], 0.64 / 1.04, places=4)

    def test_monte_carlo_injury_and_weather_adjustments(self):
        clean = run_matchup_monte_carlo(sport="nfl", sharp_prob=0.65, trials=4000, seed=7)
        impacted = run_matchup_monte_carlo(
            sport="nfl",
            sharp_prob=0.65,
            injury=InjuryContext(team_minutes_lost=32.0, starter_out_unpriced=True),
            weather=WeatherInput(wind_mph=22, precip_mm=4.0, temp_f=28),
            trials=4000,
            seed=7,
        )
        self.assertLess(impacted["blended_fair_prob"], clean["blended_fair_prob"])
        self.assertTrue(impacted["weather"]["applied"])
        self.assertIn("starter_out_unpriced_kill_switch", impacted["block_reasons"])


    def test_series_to_sport_mapping(self):
        from kalshi_pro_router import _series_to_sport
        self.assertEqual(_series_to_sport("KXNFLGAME-27JAN03DENNE-DEN"), "nfl")
        self.assertEqual(_series_to_sport("KXNCAAMBGAME-26DEC28UWFLTARL-TARL"), "ncaab")
        self.assertEqual(_series_to_sport("KXEPLGAME-27JAN06LEEMCI-MCI"), "soccer")


    def test_parse_kalshi_game_ticker(self):
        from team_lookup import count_team_kill_switches, parse_kalshi_game_ticker

        nfl = parse_kalshi_game_ticker("KXNFLGAME-27JAN03DENNE-DEN", "nfl")
        self.assertEqual(nfl["away_name"], "Denver Broncos")
        self.assertEqual(nfl["home_name"], "New England Patriots")
        self.assertEqual(nfl["target_name"], "Denver Broncos")

        nhl = parse_kalshi_game_ticker("KXNHLGAME-26DEC31MTLTB-TB", "nhl")
        self.assertEqual(nhl["away_name"], "Montreal Canadiens")
        self.assertEqual(nhl["home_name"], "Tampa Bay Lightning")

        ks = [{"team": "Denver Broncos"}, {"team": "Miami Heat"}]
        self.assertEqual(count_team_kill_switches(ks, "Denver Broncos"), 1)


if __name__ == "__main__":
    unittest.main()
