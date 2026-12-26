import unittest
from fair_value_research import (
    InjuryContext, WeatherInput, devig_multiplicative,
    run_matchup_monte_carlo, sharp_consensus_from_odds,
)


class TestFairValueResearch(unittest.TestCase):
    def test_devig_removes_vig_proportionally(self):
        p_home, p_away = devig_multiplicative(0.55, 0.50)
        self.assertAlmostEqual(p_home + p_away, 1.0, places=5)
        self.assertGreater(p_home, p_away)

    def test_sharp_consensus_from_odds_rows(self):
        rows = [
            {"sportsbook": "fanduel", "market_type": "moneyline", "home_team": "Dallas Mavericks",
             "away_team": "Phoenix Suns", "selection": "Dallas Mavericks", "odds_probability": 0.64},
            {"sportsbook": "fanduel", "market_type": "moneyline", "home_team": "Dallas Mavericks",
             "away_team": "Phoenix Suns", "selection": "Phoenix Suns", "odds_probability": 0.40},
        ]
        res = sharp_consensus_from_odds(rows, home_team="Dallas Mavericks", away_team="Phoenix Suns", target_team="Dallas Mavericks")
        self.assertIsNotNone(res)
        self.assertEqual(res["books_used"], 1)
        self.assertAlmostEqual(res["sharp_prob"], 0.64 / 1.04, places=4)

    def test_monte_carlo_injury_and_weather_adjustments(self):
        clean = run_matchup_monte_carlo(sport="nfl", sharp_prob=0.65, trials=4000, seed=7)
        impacted = run_matchup_monte_carlo(
            sport="nfl", sharp_prob=0.65,
            injury=InjuryContext(team_minutes_lost=32.0, starter_out_unpriced=True),
            weather=WeatherInput(wind_mph=22, precip_mm=4.0, temp_f=28),
            trials=4000, seed=7,
        )
        self.assertLess(impacted["blended_fair_prob"], clean["blended_fair_prob"])
        self.assertTrue(impacted["weather"]["applied"])
        self.assertIn("starter_out_unpriced_kill_switch", impacted["block_reasons"])

    def test_series_to_sport_and_sharp_routing(self):
        from kalshi_pro_router import _series_to_sport, _sharp_sport_for_ticker
        self.assertEqual(_series_to_sport("KXNFLGAME-27JAN03DENNE-DEN"), "nfl")
        self.assertEqual(_series_to_sport("KXNCAAMBGAME-26DEC28UWFLTARL-TARL"), "ncaab")
        self.assertEqual(_series_to_sport("KXEPLGAME-27JAN06LEEMCI-MCI"), "soccer")
        self.assertEqual(_sharp_sport_for_ticker("KXEPLGAME-27JAN06LEEMCI-MCI", "soccer"), "epl")
        self.assertEqual(_sharp_sport_for_ticker("KXLALIGAGAME-27JAN03VILSEV-VIL", "soccer"), "soccer")
        self.assertEqual(_sharp_sport_for_ticker("KXNCAAMBGAME-26DEC28UWFLTARL-TARL", "ncaab"), "cbb")
        self.assertEqual(_sharp_sport_for_ticker("KXNCAAFGAME-26DEC30MIAUTAH-UTAH", "ncaaf"), "cfb")

    def test_parse_kalshi_game_ticker(self):
        from team_lookup import count_team_kill_switches, parse_kalshi_game_ticker

        nfl = parse_kalshi_game_ticker("KXNFLGAME-27JAN03DENNE-DEN", "nfl")
        self.assertEqual((nfl["away_name"], nfl["home_name"], nfl["target_name"]), ("Denver Broncos", "New England Patriots", "Denver Broncos"))

        nhl = parse_kalshi_game_ticker("KXNHLGAME-26DEC31MTLTB-TB", "nhl")
        self.assertEqual((nhl["away_name"], nhl["home_name"]), ("Montreal Canadiens", "Tampa Bay Lightning"))

        epl = parse_kalshi_game_ticker("KXEPLGAME-27JAN06LEEMCI-MCI", "soccer")
        self.assertEqual((epl["away_name"], epl["home_name"], epl["target_name"]), ("Leeds United", "Manchester City", "Manchester City"))

        bun = parse_kalshi_game_ticker("KXBUNDESLIGAGAME-27JAN08BVBM05-TIE", "soccer")
        self.assertEqual((bun["away_name"], bun["home_name"], bun["target_name"]), ("Borussia Dortmund", "Mainz 05", "Draw"))

        lal = parse_kalshi_game_ticker("KXLALIGAGAME-27JAN03VILSEV-VIL", "soccer")
        self.assertEqual((lal["away_name"], lal["home_name"]), ("Villarreal", "Sevilla"))
        rvc = parse_kalshi_game_ticker("KXLALIGAGAME-27JAN02RVCATM-TIE", "soccer")
        self.assertEqual((rvc["away_name"], rvc["home_name"], rvc["target_name"]), ("Rayo Vallecano", "Atletico Madrid", "Draw"))

        ncaab = parse_kalshi_game_ticker("KXNCAAMBGAME-26DEC28UWFLTARL-TARL", "ncaab")
        self.assertEqual((ncaab["away_name"], ncaab["home_name"]), ("West Florida", "Tarleton State"))

        ncaaw = parse_kalshi_game_ticker("KXNCAAWBGAME-26DEC28UTAWFLA-UTA", "ncaab")
        self.assertEqual((ncaaw["away_name"], ncaaw["home_name"]), ("Utah", "West Florida"))

        ncaaf = parse_kalshi_game_ticker("KXNCAAFGAME-26DEC30MIAUTAH-UTAH", "ncaaf")
        self.assertEqual((ncaaf["away_name"], ncaaf["home_name"]), ("Miami", "Utah"))

        ks = [{"team": "Denver Broncos"}, {"team": "Miami Heat"}]
        self.assertEqual(count_team_kill_switches(ks, "Denver Broncos"), 1)
        self.assertEqual(count_team_kill_switches(ks, "Draw"), 0)


    def test_three_way_soccer_and_accent_matching(self):
        rows = [
            {"sportsbook": "fanduel", "market_type": "h2h", "home_team": "Atlético Madrid", "away_team": "Rayo Vallecano", "selection": "Atlético Madrid", "odds_probability": 0.60},
            {"sportsbook": "fanduel", "market_type": "h2h", "home_team": "Atlético Madrid", "away_team": "Rayo Vallecano", "selection": "Rayo Vallecano", "odds_probability": 0.20},
            {"sportsbook": "fanduel", "market_type": "h2h", "home_team": "Atlético Madrid", "away_team": "Rayo Vallecano", "selection": "Draw", "odds_probability": 0.25},
        ]
        res_home = sharp_consensus_from_odds(rows, home_team="Atletico Madrid", away_team="Rayo Vallecano", target_team="Atletico Madrid")
        res_draw = sharp_consensus_from_odds(rows, home_team="Atletico Madrid", away_team="Rayo Vallecano", target_team="Draw")
        self.assertIsNotNone(res_home)
        self.assertIsNotNone(res_draw)
        self.assertAlmostEqual(res_home["sharp_prob"], 0.60 / 1.05, places=4)
        self.assertAlmostEqual(res_draw["sharp_prob"], 0.25 / 1.05, places=4)


if __name__ == "__main__":
    unittest.main()
