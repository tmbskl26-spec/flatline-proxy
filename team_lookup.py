"""Kalshi ticker team-code lookup for US pro, college (NCAAB/NCAAF), soccer, and NFL stadium weather coords."""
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

EPL_TEAMS = {
    "ARS": "Arsenal", "AVL": "Aston Villa", "BOU": "Bournemouth", "BRE": "Brentford",
    "BRI": "Brighton", "BHA": "Brighton", "BUR": "Burnley", "CHE": "Chelsea",
    "CRY": "Crystal Palace", "EVE": "Everton", "FUL": "Fulham", "IPS": "Ipswich Town",
    "LEE": "Leeds United", "LEI": "Leicester City", "LIV": "Liverpool", "LUT": "Luton Town",
    "MCI": "Manchester City", "MUN": "Manchester United", "NEW": "Newcastle United",
    "NFO": "Nottingham Forest", "NOT": "Nottingham Forest", "SHU": "Sheffield United",
    "SOU": "Southampton", "SUN": "Sunderland", "TOT": "Tottenham Hotspur",
    "WHU": "West Ham United", "WOL": "Wolverhampton Wanderers",
}

LALIGA_TEAMS = {
    "ALA": "Alaves", "ATH": "Athletic Club", "ATM": "Atletico Madrid", "BAR": "Barcelona",
    "BET": "Real Betis", "CEL": "Celta Vigo", "RCC": "Celta Vigo", "DEP": "Deportivo",
    "ESP": "Espanyol", "GET": "Getafe", "GIR": "Girona", "LPA": "Las Palmas",
    "LEG": "Leganes", "MLL": "Mallorca", "OSA": "Osasuna", "RAY": "Rayo Vallecano", "RVC": "Rayo Vallecano",
    "RMA": "Real Madrid", "RSO": "Real Sociedad", "SAN": "Racing Santander",
    "SEV": "Sevilla", "VAL": "Valencia", "VCF": "Valencia", "LEV": "Levante", "VLL": "Real Valladolid", "VIL": "Villarreal",
}

SERIEA_TEAMS = {
    "ATA": "Atalanta", "BOL": "Bologna", "CAG": "Cagliari", "COM": "Como",
    "EMP": "Empoli", "FIO": "Fiorentina", "GEN": "Genoa", "INT": "Inter Milan",
    "JUV": "Juventus", "LAZ": "Lazio", "LEC": "Lecce", "MIL": "AC Milan",
    "MON": "Monza", "NAP": "Napoli", "PAR": "Parma", "ROM": "Roma",
    "SAS": "Sassuolo", "TOR": "Torino", "UDI": "Udinese", "VEN": "Venezia",
    "VER": "Hellas Verona",
}

BUNDESLIGA_TEAMS = {
    "AUG": "Augsburg", "BMG": "Borussia Monchengladbach", "BOC": "Bochum",
    "BVB": "Borussia Dortmund", "EIN": "Eintracht Frankfurt", "SGE": "Eintracht Frankfurt",
    "FCB": "Bayern Munich", "FCK": "Cologne", "KOE": "Cologne", "FRE": "Freiburg",
    "HDH": "Heidenheim", "HEI": "Heidenheim", "HOF": "Hoffenheim", "KSV": "Holstein Kiel",
    "LEV": "Bayer Leverkusen", "B04": "Bayer Leverkusen", "M05": "Mainz 05",
    "RBL": "RB Leipzig", "STP": "St. Pauli", "STU": "VfB Stuttgart",
    "UNI": "Union Berlin", "FCU": "Union Berlin", "WOB": "Wolfsburg", "SVW": "Werder Bremen",
}

LIGUE1_TEAMS = {
    "ANG": "Angers", "AUX": "Auxerre", "BRE": "Brest", "FCL": "Lorient",
    "HAC": "Le Havre", "LIL": "Lille", "STB": "Brest", "OLM": "Marseille", "LOS": "Lille", "LYO": "Lyon", "OL": "Lyon",
    "MAN": "Le Mans", "MON": "Monaco", "ASM": "Monaco", "MPL": "Montpellier",
    "NAN": "Nantes", "NIC": "Nice", "OGC": "Nice", "OM": "Marseille", "MAR": "Marseille",
    "PSG": "Paris Saint-Germain", "RCS": "Strasbourg", "STR": "Strasbourg",
    "REI": "Reims", "REN": "Rennes", "SRFC": "Rennes", "RCL": "Lens", "LEN": "Lens",
    "STE": "Saint-Etienne", "TFC": "Toulouse", "TOU": "Toulouse",
}

MLS_TEAMS = {
    "ATL": "Atlanta United", "ATX": "Austin FC", "CHI": "Chicago Fire",
    "CIN": "FC Cincinnati", "CLB": "Columbus Crew", "CLT": "Charlotte FC",
    "COL": "Colorado Rapids", "DAL": "FC Dallas", "DC": "D.C. United",
    "HOU": "Houston Dynamo", "LAFC": "LAFC", "LAG": "LA Galaxy", "MIA": "Inter Miami",
    "MIN": "Minnesota United", "MTL": "CF Montreal", "NE": "New England Revolution",
    "NSH": "Nashville SC", "NYC": "New York City FC", "NYR": "New York Red Bulls",
    "ORL": "Orlando City", "PHI": "Philadelphia Union", "POR": "Portland Timbers",
    "RSL": "Real Salt Lake", "SD": "San Diego FC", "SEA": "Seattle Sounders",
    "SJ": "San Jose Earthquakes", "SKC": "Sporting Kansas City", "STL": "St. Louis City",
    "TOR": "Toronto FC", "VAN": "Vancouver Whitecaps",
}

SOCCER_TEAMS: dict[str, str] = {}
for _lm in (EPL_TEAMS, LALIGA_TEAMS, SERIEA_TEAMS, BUNDESLIGA_TEAMS, LIGUE1_TEAMS, MLS_TEAMS):
    for _k, _v in _lm.items():
        SOCCER_TEAMS.setdefault(_k, _v)

NCAAB_TEAMS = {
    "ALA": "Alabama", "ARIZ": "Arizona", "ARK": "Arkansas", "ASU": "Arizona State",
    "AUB": "Auburn", "BAY": "Baylor", "BYU": "BYU", "CIN": "Cincinnati",
    "CLEM": "Clemson", "COLO": "Colorado", "CONN": "UConn", "UCONN": "UConn",
    "CREI": "Creighton", "DAY": "Dayton", "DUKE": "Duke", "FLA": "Florida",
    "FSU": "Florida State", "GONZ": "Gonzaga", "ZAGA": "Gonzaga", "GT": "Georgia Tech",
    "HOU": "Houston", "ILL": "Illinois", "IND": "Indiana", "IU": "Indiana",
    "IOWA": "Iowa", "ISU": "Iowa State", "KU": "Kansas", "KSU": "Kansas State",
    "UK": "Kentucky", "LOU": "Louisville", "LSU": "LSU", "MARQ": "Marquette",
    "MD": "Maryland", "MEM": "Memphis", "MIA": "Miami FL", "MICH": "Michigan",
    "MSU": "Michigan State", "MIZZ": "Missouri", "NCST": "NC State", "NEB": "Nebraska",
    "NM": "New Mexico", "NU": "Northwestern", "NW": "Northwestern", "OSU": "Ohio State",
    "OKLA": "Oklahoma", "OU": "Oklahoma", "MISS": "Ole Miss", "OM": "Ole Miss",
    "ORE": "Oregon", "PSU": "Penn State", "PITT": "Pittsburgh", "PROV": "Providence",
    "PUR": "Purdue", "RUTG": "Rutgers", "SC": "South Carolina", "SDST": "San Diego State",
    "SJU": "St. John's", "SMU": "SMU", "STAN": "Stanford", "SYR": "Syracuse",
    "TAMU": "Texas A&M", "TARL": "Tarleton State", "TCU": "TCU", "TENN": "Tennessee",
    "TEX": "Texas", "TTU": "Texas Tech", "UCLA": "UCLA", "UNC": "North Carolina",
    "USC": "USC", "UTA": "Utah", "UTAH": "Utah", "UVA": "Virginia",
    "UW": "Washington", "UWFL": "West Florida", "WFLA": "West Florida", "VAN": "Vanderbilt",
    "VAND": "Vanderbilt", "VILL": "Villanova", "VT": "Virginia Tech", "WAKE": "Wake Forest",
    "WISC": "Wisconsin", "WVU": "West Virginia", "XAV": "Xavier",
}

NCAAF_TEAMS = {
    "ALA": "Alabama", "ARIZ": "Arizona", "ARK": "Arkansas", "ARMY": "Army",
    "ASU": "Arizona State", "AUB": "Auburn", "BAY": "Baylor", "BOIS": "Boise State",
    "BSU": "Boise State", "BYU": "BYU", "CAL": "California", "CIN": "Cincinnati",
    "CLEM": "Clemson", "COLO": "Colorado", "DUKE": "Duke", "FLA": "Florida",
    "FSU": "Florida State", "UGA": "Georgia", "GT": "Georgia Tech", "HOU": "Houston",
    "ILL": "Illinois", "IND": "Indiana", "IU": "Indiana", "IOWA": "Iowa",
    "ISU": "Iowa State", "KU": "Kansas", "KSU": "Kansas State", "UK": "Kentucky",
    "LOU": "Louisville", "LSU": "LSU", "MD": "Maryland", "MEM": "Memphis",
    "MIA": "Miami", "MICH": "Michigan", "MINN": "Minnesota", "MISS": "Ole Miss",
    "MIZZ": "Missouri", "MSU": "Michigan State", "MTST": "Montana State", "NAVY": "Navy",
    "NCST": "NC State", "ND": "Notre Dame", "NEB": "Nebraska", "NU": "Northwestern",
    "NW": "Northwestern", "OKLA": "Oklahoma", "OKST": "Oklahoma State", "OM": "Ole Miss",
    "ORE": "Oregon", "OSU": "Ohio State", "PITT": "Pittsburgh", "PSU": "Penn State",
    "PUR": "Purdue", "RUTG": "Rutgers", "SC": "South Carolina", "SCAR": "South Carolina",
    "SDST": "South Dakota State", "SDSU": "San Diego State", "SMU": "SMU",
    "STAN": "Stanford", "SYR": "Syracuse", "TAMU": "Texas A&M", "TCU": "TCU",
    "TENN": "Tennessee", "TEX": "Texas", "TTU": "Texas Tech", "TULN": "Tulane",
    "UCLA": "UCLA", "UNC": "North Carolina", "UNLV": "UNLV", "USC": "USC",
    "UTAH": "Utah", "UVA": "Virginia", "UW": "Washington", "VAN": "Vanderbilt",
    "VT": "Virginia Tech", "WAKE": "Wake Forest", "WISC": "Wisconsin", "WVU": "West Virginia",
}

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
    "nba": NBA_TEAMS, "nfl": NFL_TEAMS, "nhl": NHL_TEAMS,
    "ncaab": NCAAB_TEAMS, "cbb": NCAAB_TEAMS,
    "ncaaf": NCAAF_TEAMS, "cfb": NCAAF_TEAMS,
    "epl": EPL_TEAMS, "laliga": LALIGA_TEAMS, "seriea": SERIEA_TEAMS,
    "bundesliga": BUNDESLIGA_TEAMS, "ligue1": LIGUE1_TEAMS, "mls": MLS_TEAMS,
    "soccer": SOCCER_TEAMS,
}

_SOCCER_PREFIX_TO_LEAGUE = (
    ("KXEPLGAME", "epl"), ("KXLALIGAGAME", "laliga"), ("KXSERIEAGAME", "seriea"),
    ("KXBUNDESLIGAGAME", "bundesliga"), ("KXLIGUE1GAME", "ligue1"), ("KXMLSGAME", "mls"),
)


def _league_key_for_ticker(ticker: str, sport: str) -> str:
    s = sport.lower()
    if s == "soccer":
        t = ticker.upper()
        for prefix, league in _SOCCER_PREFIX_TO_LEAGUE:
            if t.startswith(prefix):
                return league
    return s


def resolve_team_name(sport: str, code: str) -> Optional[str]:
    return _LEAGUE_MAPS.get(sport.lower(), {}).get(code.upper())


def parse_kalshi_game_ticker(ticker: str, sport: str) -> dict[str, Optional[str]]:
    """Parse away/home/target team names from e.g. KXNFLGAME-27JAN03DENNE-DEN or KXBUNDESLIGAGAME-27JAN08BVBM05-TIE."""
    parts = ticker.upper().split("-")
    if len(parts) < 3:
        return {
            "target_code": None, "target_name": None,
            "away_code": None, "home_code": None,
            "away_name": None, "home_name": None,
        }
    target_code = parts[-1]
    mid = parts[1]
    matchup = mid[7:] if len(mid) > 7 and mid[:2].isdigit() else mid
    league_key = _league_key_for_ticker(ticker, sport)
    lmap = _LEAGUE_MAPS.get(league_key, {})
    away_code = home_code = None
    for ac in sorted(lmap.keys(), key=len, reverse=True):
        if matchup.startswith(ac):
            rem = matchup[len(ac):]
            if rem in lmap:
                away_code, home_code = ac, rem
                break
    is_soccer = league_key in ("epl", "laliga", "seriea", "bundesliga", "ligue1", "mls", "soccer")
    target_name = "Draw" if (is_soccer and target_code == "TIE") else lmap.get(target_code)
    return {
        "target_code": target_code, "target_name": target_name,
        "away_code": away_code, "home_code": home_code,
        "away_name": lmap.get(away_code) if away_code else None,
        "home_name": lmap.get(home_code) if home_code else None,
    }


def count_team_kill_switches(kill_switches: list[dict], team_name: Optional[str]) -> int:
    if not team_name or team_name == "Draw":
        return 0
    t_low = team_name.lower()
    t_last = t_low.split()[-1]
    cnt = 0
    for ks in kill_switches:
        kteam = str(ks.get("team") or "").lower()
        if kteam and (t_low in kteam or kteam in t_low or t_last in kteam):
            cnt += 1
    return cnt
