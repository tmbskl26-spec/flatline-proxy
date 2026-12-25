"""Kalshi ticker team-code lookup for US major pro sports + NFL stadium weather coords."""
from __future__ import annotations

from typing import Optional, Tuple

# 3-letter / 2-letter Kalshi ticker suffixes -> full team name
NBA_TEAMS = {
    "ATL": "Atlanta Hawks", "BOS": "Boston Celtics", "BKN": "Brooklyn Nets",
    "CHA": "Charlotte Hornets", "CHI": "Chicago Bulls", "CLE": "Cleveland Cavaliers",
    "DAL": "Dallas Mavericks", "DEN": "Denver Nuggets", "DET": "Detroit Pistons",
    "GSW": "Golden State Warriors", "HOU": "Houston Rockets", "IND": "Indiana Pacers",
    "LAC": "LA Clippers", "LAL": "Los Angeles Lakers", "MEM": "Memphis Grizzlies",
    "MIA": "Miami Heat", "MIL": "Milwaukee Bucks", "MIN": "Minnesota Timberwolves",
    "NOP": "New Orleans Pelicans", "NYK": "New York Knicks", "OKC": "Oklahoma City Thunder",
    "ORL": "Orlando Magic", "PHI": "Philadelphia 76ers", "PHX": "Phoenix Suns",
    "POR": "Portland Trail Blazers", "SAC": "Sacramento Kings", "SAS": "San Antonio Spurs",
    "TOR": "Toronto Raptors", "UTA": "Utah Jazz", "WAS": "Washington Wizards",
}

NFL_TEAMS = {
    "ARI": "Arizona Cardinals", "ATL": "Atlanta Falcons", "BAL": "Baltimore Ravens",
    "BUF": "Buffalo Bills", "CAR": "Carolina Panthers", "CHI": "Chicago Bears",
    "CIN": "Cincinnati Bengals", "CLE": "Cleveland Browns", "DAL": "Dallas Cowboys",
    "DEN": "Denver Broncos", "DET": "Detroit Lions", "GB": "Green Bay Packers",
    "HOU": "Houston Texans", "IND": "Indianapolis Colts", "JAX": "Jacksonville Jaguars",
    "KC": "Kansas City Chiefs", "LV": "Las Vegas Raiders", "LAC": "Los Angeles Chargers",
    "LAR": "Los Angeles Rams", "MIA": "Miami Dolphins", "MIN": "Minnesota Vikings",
    "NE": "New England Patriots", "NO": "New Orleans Saints", "NYG": "New York Giants",
    "NYJ": "New York Jets", "PHI": "Philadelphia Eagles", "PIT": "Pittsburgh Steelers",
    "SF": "San Francisco 49ers", "SEA": "Seattle Seahawks", "TB": "Tampa Bay Buccaneers",
    "TEN": "Tennessee Titans", "WAS": "Washington Commanders",
}

NHL_TEAMS = {
    "ANA": "Anaheim Ducks", "BOS": "Boston Bruins", "BUF": "Buffalo Sabres",
    "CGY": "Calgary Flames", "CAR": "Carolina Hurricanes", "CHI": "Chicago Blackhawks",
    "COL": "Colorado Avalanche", "CBJ": "Columbus Blue Jackets", "DAL": "Dallas Stars",
    "DET": "Detroit Red Wings", "EDM": "Edmonton Oilers", "FLA": "Florida Panthers",
    "LAK": "Los Angeles Kings", "LA": "Los Angeles Kings", "MIN": "Minnesota Wild",
    "MTL": "Montreal Canadiens", "NSH": "Nashville Predators", "NJD": "New Jersey Devils",
    "NJ": "New Jersey Devils", "NYI": "New York Islanders", "NYR": "New York Rangers",
    "OTT": "Ottawa Senators", "PHI": "Philadelphia Flyers", "PIT": "Pittsburgh Penguins",
    "SJS": "San Jose Sharks", "SJ": "San Jose Sharks", "SEA": "Seattle Kraken",
    "STL": "St. Louis Blues", "TBL": "Tampa Bay Lightning", "TB": "Tampa Bay Lightning",
    "TOR": "Toronto Maple Leafs", "UTA": "Utah Hockey Club", "VAN": "Vancouver Canucks",
    "VGK": "Vegas Golden Knights", "WSH": "Washington Capitals", "WPG": "Winnipeg Jets",
}

# NFL stadium coordinates: code -> (lat, lon, is_dome)
NFL_STADIUMS: dict[str, Tuple[float, float, bool]] = {
    "ARI": (33.5276, -112.2626, True), "ATL": (33.7554, -84.4010, True),
    "BAL": (39.2780, -76.6227, False), "BUF": (42.7738, -78.7870, False),
    "CAR": (35.2258, -80.8528, False), "CHI": (41.8623, -87.6167, False),
    "CIN": (39.0955, -84.5161, False), "CLE": (41.5061, -81.6995, False),
    "DAL": (32.7473, -97.0945, True), "DEN": (39.7439, -105.0201, False),
    "DET": (42.3400, -83.0456, True), "GB": (44.5013, -88.0622, False),
    "HOU": (29.6847, -95.4107, True), "IND": (39.7601, -86.1639, True),
    "JAX": (30.3239, -81.6373, False), "KC": (39.0489, -94.4839, False),
    "LV": (36.0909, -115.1833, True), "LAC": (33.9535, -118.3392, True),
    "LAR": (33.9535, -118.3392, True), "MIA": (25.9580, -80.2389, False),
    "MIN": (44.9736, -93.2575, True), "NE": (42.0909, -71.2643, False),
    "NO": (29.9511, -90.0812, True), "NYG": (40.8135, -74.0745, False),
    "NYJ": (40.8135, -74.0745, False), "PHI": (39.9008, -75.1675, False),
    "PIT": (40.4468, -80.0158, False), "SF": (37.4032, -121.9698, False),
    "SEA": (47.5952, -122.3316, False), "TB": (27.9759, -82.5033, False),
    "TEN": (36.1665, -86.7713, False), "WAS": (38.9076, -76.8645, False),
}

_LEAGUE_MAPS = {
    "nba": NBA_TEAMS,
    "nfl": NFL_TEAMS,
    "nhl": NHL_TEAMS,
}


def resolve_team_name(sport: str, code: str) -> Optional[str]:
    return _LEAGUE_MAPS.get(sport.lower(), {}).get(code.upper())


def parse_kalshi_game_ticker(ticker: str, sport: str) -> dict[str, Optional[str]]:
    """Parse away/home/target team names from e.g. KXNFLGAME-27JAN03DENNE-DEN."""
    parts = ticker.upper().split("-")
    if len(parts) < 3:
        return {"target_code": None, "target_name": None, "away_code": None, "home_code": None, "away_name": None, "home_name": None}
    target_code = parts[-1]
    mid = parts[1]
    # Strip 7-char date prefix like 27JAN03 or 26DEC29
    matchup = mid[7:] if len(mid) > 7 and mid[:2].isdigit() else mid
    lmap = _LEAGUE_MAPS.get(sport.lower(), {})
    away_code = home_code = None
    for ac in sorted(lmap.keys(), key=len, reverse=True):
        if matchup.startswith(ac):
            rem = matchup[len(ac):]
            if rem in lmap:
                away_code, home_code = ac, rem
                break
    return {
        "target_code": target_code,
        "target_name": lmap.get(target_code),
        "away_code": away_code,
        "home_code": home_code,
        "away_name": lmap.get(away_code) if away_code else None,
        "home_name": lmap.get(home_code) if home_code else None,
    }


def count_team_kill_switches(kill_switches: list[dict], team_name: Optional[str]) -> int:
    if not team_name:
        return 0
    t_low = team_name.lower()
    t_last = t_low.split()[-1]
    cnt = 0
    for ks in kill_switches:
        kteam = str(ks.get("team") or "").lower()
        if kteam and (t_low in kteam or kteam in t_low or t_last in kteam):
            cnt += 1
    return cnt
