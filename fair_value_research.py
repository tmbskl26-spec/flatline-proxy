"""Read-only, paper-only fair-probability research engine for FlatLine Pro.

Combines:
1. Multiplicative / consensus devigged sharp sportsbook probabilities
2. ESPN injury kill-switch penalties / blocks
3. Outdoor weather adjustments (wind/precip/temp for NFL/NCAAF/MLB/Soccer)
4. 10,000-trial Monte Carlo margin simulator blended with sharp consensus
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Sport-specific score-margin standard deviations (points/goals/runs)
SPORT_MARGIN_STD: Dict[str, float] = {
    "nba": 11.5,
    "ncaab": 11.0,
    "nfl": 13.5,
    "ncaaf": 16.0,
    "nhl": 2.4,
    "mlb": 3.5,
    "soccer": 1.65,
}

# Outdoor sports where wind/precip/temp materially shift scoring & win variance
OUTDOOR_SPORTS = frozenset({"nfl", "ncaaf", "mlb", "soccer"})


def _clamp_prob(p: float, eps: float = 0.005) -> float:
    return max(eps, min(1.0 - eps, float(p)))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf_approx(p: float) -> float:
    """Acklam-style rational approximation for inverse standard normal CDF."""
    p = _clamp_prob(p, 1e-6)
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00,
         3.754408661907416e00]
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
               ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
                ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / \
           (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)


def devig_multiplicative(team_implied: float, opp_implied: float) -> Tuple[float, float]:
    """Remove sportsbook vig proportionally from a 2-way moneyline pair."""
    total = float(team_implied) + float(opp_implied)
    if total <= 0:
        raise ValueError("Implied probabilities must sum to > 0")
    p_team = _clamp_prob(team_implied / total)
    p_opp = _clamp_prob(opp_implied / total)
    return round(p_team, 6), round(p_opp, 6)


def _norm_team_text(name: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    return " ".join(s.lower().replace("-", " ").replace(".", " ").split())


def sharp_consensus_from_odds(
    odds_rows: Sequence[Dict[str, Any]],
    *,
    home_team: str,
    away_team: str,
    target_team: str,
    market_type: str = "moneyline",
) -> Optional[Dict[str, Any]]:
    """Aggregate devigged sharp-book probabilities (2-way or 3-way soccer)."""
    h_low = _norm_team_text(home_team)
    a_low = _norm_team_text(away_team)
    t_low = _norm_team_text(target_team)
    by_book: Dict[str, Dict[str, float]] = {}

    for row in odds_rows:
        if row.get("market_type") not in (market_type, "h2h", "moneyline"):
            continue
        rh = _norm_team_text(row.get("home_team") or "")
        ra = _norm_team_text(row.get("away_team") or "")
        if not ((h_low and rh and (h_low in rh or rh in h_low)) and (a_low and ra and (a_low in ra or ra in a_low))):
            continue
        prob = row.get("odds_probability")
        if prob is None or not (0.0 < float(prob) < 1.0):
            continue
        book = str(row.get("sportsbook") or "unknown").lower()
        sel = _norm_team_text(row.get("selection") or "")
        entry = by_book.setdefault(book, {})
        if sel in ("draw", "tie"):
            entry["draw"] = float(prob)
        elif h_low and sel and (h_low in sel or sel in h_low):
            entry["home"] = float(prob)
        elif a_low and sel and (a_low in sel or sel in a_low):
            entry["away"] = float(prob)

    devigged: List[float] = []
    target_is_draw = t_low in ("draw", "tie")
    target_is_home = (not target_is_draw) and (t_low in h_low or h_low in t_low)
    for book, pair in by_book.items():
        if "home" in pair and "away" in pair and "draw" in pair:
            total = pair["home"] + pair["away"] + pair["draw"]
            if total > 0:
                if target_is_draw:
                    devigged.append(_clamp_prob(pair["draw"] / total))
                elif target_is_home:
                    devigged.append(_clamp_prob(pair["home"] / total))
                else:
                    devigged.append(_clamp_prob(pair["away"] / total))
        elif "home" in pair and "away" in pair and not target_is_draw:
            p_home, p_away = devig_multiplicative(pair["home"], pair["away"])
            devigged.append(p_home if target_is_home else p_away)

    if not devigged:
        return None
    devigged.sort()
    mid = len(devigged) // 2
    median_p = devigged[mid] if len(devigged) % 2 else 0.5 * (devigged[mid - 1] + devigged[mid])
    return {
        "sharp_prob": round(sum(devigged) / len(devigged), 5),
        "sharp_median_prob": round(median_p, 5),
        "books_used": len(devigged),
        "spread_across_books": round(max(devigged) - min(devigged), 5),
    }


@dataclass
class WeatherInput:
    wind_mph: float = 0.0
    precip_mm: float = 0.0
    temp_f: float = 65.0
    is_dome: bool = False


def weather_adjustment_factor(sport: str, w: Optional[WeatherInput]) -> Dict[str, Any]:
    """Estimate variance compression / underdog pull from severe outdoor weather."""
    s = sport.lower()
    if w is None or w.is_dome or s not in OUTDOOR_SPORTS:
        return {"applied": False, "std_mult": 1.0, "favorite_edge_penalty": 0.0, "note": "indoor_or_clear"}
    penalty = 0.0
    std_mult = 1.0
    notes: List[str] = []
    if w.wind_mph >= 15:
        extra = min(0.03, (w.wind_mph - 12.0) * 0.002)
        penalty += extra
        std_mult *= 0.96
        notes.append(f"wind_{w.wind_mph:.0f}mph")
    if w.precip_mm >= 2.0:
        penalty += min(0.02, w.precip_mm * 0.003)
        std_mult *= 1.04
        notes.append(f"precip_{w.precip_mm:.1f}mm")
    if w.temp_f <= 30.0:
        penalty += 0.008
        notes.append(f"cold_{w.temp_f:.0f}F")
    return {
        "applied": bool(notes),
        "std_mult": round(std_mult, 4),
        "favorite_edge_penalty": round(min(0.045, penalty), 5),
        "note": ",".join(notes) if notes else "mild",
    }


@dataclass
class InjuryContext:
    team_kill_switches: int = 0
    opp_kill_switches: int = 0
    team_minutes_lost: float = 0.0
    opp_minutes_lost: float = 0.0
    starter_out_unpriced: bool = False


def run_matchup_monte_carlo(
    *,
    sport: str,
    sharp_prob: float,
    model_margin_adj: float = 0.0,
    injury: Optional[InjuryContext] = None,
    weather: Optional[WeatherInput] = None,
    sharp_weight: float = 0.70,
    trials: int = 10_000,
    seed: int = 42,
) -> Dict[str, Any]:
    """Run deterministic Monte Carlo win-probability simulation and blend with sharp books."""
    s = sport.lower()
    base_std = SPORT_MARGIN_STD.get(s, 10.0)
    wx = weather_adjustment_factor(s, weather)
    sim_std = base_std * wx["std_mult"]

    # Convert devigged sharp probability to implied expected margin
    implied_margin = _norm_ppf_approx(sharp_prob) * base_std

    # Apply injury margin adjustment (~0.08 pts per net lost minute, conservative cap)
    inj = injury or InjuryContext()
    net_min_diff = inj.opp_minutes_lost - inj.team_minutes_lost
    inj_margin_adj = max(-6.0, min(6.0, net_min_diff * 0.08))

    # Severe weather slightly pulls favorites toward 50/50
    fav_sign = 1.0 if sharp_prob >= 0.5 else -1.0
    wx_margin_adj = -fav_sign * wx["favorite_edge_penalty"] * base_std * 2.5

    mu = implied_margin + model_margin_adj + inj_margin_adj + wx_margin_adj

    rng = random.Random(seed)
    wins = 0
    for _ in range(trials):
        if rng.gauss(mu, sim_std) > 0.0:
            wins += 1

    mc_prob = wins / trials
    mc_se = math.sqrt(max(mc_prob * (1.0 - mc_prob), 1e-6) / trials)
    analytic_prob = _norm_cdf(mu / sim_std)

    w = max(0.0, min(1.0, sharp_weight))
    blended_prob = _clamp_prob(w * sharp_prob + (1.0 - w) * mc_prob)

    reasons: List[str] = []
    if inj.starter_out_unpriced:
        reasons.append("starter_out_unpriced_kill_switch")

    return {
        "sport": s,
        "trials": trials,
        "sharp_prob": round(sharp_prob, 5),
        "mc_prob": round(mc_prob, 5),
        "mc_se": round(mc_se, 5),
        "analytic_prob": round(analytic_prob, 5),
        "blended_fair_prob": round(blended_prob, 5),
        "implied_margin": round(implied_margin, 3),
        "adjusted_margin": round(mu, 3),
        "injury_margin_adj": round(inj_margin_adj, 3),
        "weather": wx,
        "block_reasons": reasons,
        "paper_only": True,
    }
