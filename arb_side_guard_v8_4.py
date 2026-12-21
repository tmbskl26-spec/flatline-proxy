"""
FlatLine Pro v8.4 — Universal Cross-Venue Side Guard & Hedge/Arb Classifier
Strictly US-compliant (Kalshi v2 + Polymarket US only).

Prevents outcome-side inversions (e.g., Merrimack vs Maine where both legs
bought Maine @ 30c and falsely reported +61.53% P1_ARB) across every sport
and market type, and separates guaranteed arbs from hedges and anomalies.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional
import re


# Classification constants
VERIFIED_ARB = "VERIFIED_ARB"            # True guaranteed profit after fees & depth
POTENTIAL_HEDGE = "POTENTIAL_HEDGE"      # Tight low-hold (-2.0% to 0.0%); hedge/rebate lane
ANOMALY_QUARANTINED = "ANOMALY_QUARANTINED"  # Side inversion, stale/empty leg, or implausible ROI
SINGLE_VENUE_EDGE = "SINGLE_VENUE_EDGE"  # Crypto buckets, perps, stocks, macro, single-venue props
PASS_WIDE = "PASS_WIDE"                  # Verified opposite legs, hold too wide (<-2.0%)

# Volume / liquidity tier constants (execution guidance)
HIGH_LIQ = "HIGH_LIQ"                    # >=1,000 contracts and <=2.0c spread
MM_QUOTED = "MM_QUOTED"                  # <1,000 contracts and <=2.0c spread
WIDE_HIGH_VOL = "WIDE_HIGH_VOL"          # >=1,000 contracts and >2.0c spread
THIN_MAKER_ONLY = "THIN_MAKER_ONLY"      # <1,000 contracts and (>2.0c spread or missing)

# Sanity ceilings for non-quarantined sports arbs (fraction of stake)
MAX_PLAUSIBLE_SPORTS_ARB_ROI_PCT = 12.0  # >12% on 2-way sports requires manual audit
MAX_HEDGE_HOLD_LOSS_PCT = -2.0           # Tighter than -2.0% flagged as POTENTIAL_HEDGE


def _norm(text: str) -> str:
    """Normalize team/outcome string for deterministic matching."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _extract_pm_yes_team(pm_question: str, pm_yes_label: Optional[str]) -> Optional[str]:
    """
    Determine which exact team/outcome resolves Polymarket US YES.
    Prefers explicit outcome label when present; otherwise guards against
    ambiguous 'Team A vs Team B' questions without a clear winner label.
    """
    if pm_yes_label:
        cleaned = _norm(pm_yes_label)
        if cleaned not in ("yes", "no", ""):
            return cleaned
    return None


def _tokens_match(a: str, b: str) -> bool:
    """Strict token overlap check with short-code awareness."""
    ta = set(_norm(a).split())
    tb = set(_norm(b).split())
    if not ta or not tb:
        return False
    # Exact match or full subset (e.g., "maine" in "maine black bears")
    if ta == tb or ta.issubset(tb) or tb.issubset(ta):
        return True
    # Substring match for abbreviated tickers (e.g., "merri" <-> "merrimack")
    for x in ta:
        for y in tb:
            if len(x) >= 4 and len(y) >= 4 and (x.startswith(y) or y.startswith(x)):
                return True
    return False


@dataclass
class GuardResult:
    classification: str          # VERIFIED_ARB | POTENTIAL_HEDGE | ANOMALY_QUARANTINED | SINGLE_VENUE_EDGE | PASS_WIDE
    guaranteed_profit: bool
    opposite_legs_verified: bool
    net_roi_pct: float
    kalshi_effective_team: Optional[str]
    pm_effective_team: Optional[str]
    reasons: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def classify_opportunity(
    *,
    category: str,               # "sports" | "crypto" | "finance" | "stocks" | "perps" | "prop"
    market_kind: str,            # "moneyline_2way" | "spread" | "total" | "moneyline_3way" | "single_venue"
    net_roi_pct: float,
    kalshi_yes_team: str,
    kalshi_no_team: Optional[str],
    kalshi_side: str,            # "yes" | "no"
    kalshi_bid: Optional[float],
    kalshi_ask: Optional[float],
    pm_yes_team: Optional[str],
    pm_no_team: Optional[str],
    pm_side: str,                # "yes" | "no"
    pm_bid: Optional[float],
    pm_ask: Optional[float],
    line_kalshi: Optional[float] = None,
    line_pm: Optional[float] = None,
    matched_contracts: float = 0.0,
    min_contracts: float = 10.0,
) -> GuardResult:
    """
    Universal pre-trade guard for FlatLine Pro v8.4.
    Never marks a pair VERIFIED_ARB unless:
      1. Category is paired cross-venue (non-crypto/stocks/perps single-venue).
      2. Exact opposite outcomes are deterministically verified (no double-side buys).
      3. Lines match identically (for spreads/totals).
      4. Neither side is 3-way unguarded.
      5. Orderbooks have valid pricing, minimum depth, and ROI passes anomaly bounds.
    """
    reasons: list[str] = []
    cat = (category or "").lower()

    # Non-arb single-venue lanes (crypto 15m/daily buckets, stocks, perps, macro, player props)
    if cat in ("crypto", "stocks", "perps", "finance", "macro", "prop") or market_kind == "single_venue":
        return GuardResult(
            classification=SINGLE_VENUE_EDGE,
            guaranteed_profit=False,
            opposite_legs_verified=False,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=kalshi_yes_team if kalshi_side == "yes" else kalshi_no_team,
            pm_effective_team=None,
            reasons=["Single-venue lane outside cross-venue arb classification."],
        )

    # Guard 1: 3-way soccer/draw markets require a third hedge leg (never 2-leg guaranteed)
    if market_kind == "moneyline_3way":
        reasons.append("3-way market (tie outcome exists); 2-leg pair cannot guarantee profit.")
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=False,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=None,
            pm_effective_team=None,
            reasons=reasons,
        )

    # Guard 2: Spreads/totals require exact line match
    if market_kind in ("spread", "total"):
        if line_kalshi is None or line_pm is None or abs(float(line_kalshi) - float(line_pm)) > 1e-6:
            reasons.append(f"Line mismatch: kalshi={line_kalshi} vs pm={line_pm}.")
            return GuardResult(
                classification=ANOMALY_QUARANTINED,
                guaranteed_profit=False,
                opposite_legs_verified=False,
                net_roi_pct=round(net_roi_pct, 2),
                kalshi_effective_team=None,
                pm_effective_team=None,
                reasons=reasons,
            )

    # Resolve which team each leg actually BUYS
    k_side = (kalshi_side or "").lower()
    p_side = (pm_side or "").lower()
    k_eff = kalshi_yes_team if k_side == "yes" else kalshi_no_team
    p_eff = pm_yes_team if p_side == "yes" else pm_no_team

    # Guard 3: Require explicit outcome labels on both legs
    if not k_eff or not p_eff:
        reasons.append("Missing explicit outcome label on one or both legs; refusing to assume opposition.")
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=False,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    # Guard 4: Block SAME-TEAM double exposure (the Merrimack vs Maine bug)
    if _tokens_match(k_eff, p_eff):
        reasons.append(
            f"OUTCOME-SIDE INVERSION: Both legs buy the same side ({k_eff!r} vs {p_eff!r})."
        )
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=False,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    # Guard 5: Price sanity & combined cost check (guaranteed payout = $1.00 before fees)
    if kalshi_ask is None or pm_ask is None or kalshi_ask <= 0 or pm_ask <= 0:
        reasons.append("Missing or zero ask price on one or both legs.")
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=True,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    combined_ask = float(kalshi_ask) + float(pm_ask)
    if net_roi_pct > 0 and combined_ask >= 1.0:
        reasons.append(
            f"Math contradiction: claimed +{net_roi_pct:.2f}% ROI but ask sum={combined_ask:.4f} >= $1.00."
        )
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=True,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    # Guard 6: Anomaly ceiling (catch stale quotes / unlisted withdrawals)
    if net_roi_pct > MAX_PLAUSIBLE_SPORTS_ARB_ROI_PCT:
        reasons.append(
            f"Implausible sports ROI (+{net_roi_pct:.2f}% > {MAX_PLAUSIBLE_SPORTS_ARB_ROI_PCT:.1f}% ceiling); quarantined for manual check."
        )
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=True,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    # Guard 7: Minimum fillable liquidity & bid presence warning
    if matched_contracts < min_contracts:
        reasons.append(f"Insufficient fillable depth ({matched_contracts} < {min_contracts} contracts).")
        return GuardResult(
            classification=ANOMALY_QUARANTINED,
            guaranteed_profit=False,
            opposite_legs_verified=True,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    if kalshi_bid is None or pm_bid is None:
        reasons.append("One-sided book (missing bid on at least one venue); elevated fill/skew risk.")

    # Final classification
    if net_roi_pct > 0.0:
        return GuardResult(
            classification=VERIFIED_ARB,
            guaranteed_profit=True,
            opposite_legs_verified=True,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons or ["Opposite legs verified; net ROI > 0% after fees and VWAP depth."],
        )

    if net_roi_pct >= MAX_HEDGE_HOLD_LOSS_PCT:
        reasons.append("Tight low-hold hedge/rebate candidate (not guaranteed profit).")
        return GuardResult(
            classification=POTENTIAL_HEDGE,
            guaranteed_profit=False,
            opposite_legs_verified=True,
            net_roi_pct=round(net_roi_pct, 2),
            kalshi_effective_team=k_eff,
            pm_effective_team=p_eff,
            reasons=reasons,
        )

    return GuardResult(
        classification=PASS_WIDE,
        guaranteed_profit=False,
        opposite_legs_verified=True,
        net_roi_pct=round(net_roi_pct, 2),
        kalshi_effective_team=k_eff,
        pm_effective_team=p_eff,
        reasons=reasons or ["Verified opposite legs, but hold exceeds -2.0% threshold."],
    )


def classify_volume_tier(
    volume: Optional[float],
    market_width_cents: Optional[float],
    high_vol_threshold: float = 1000.0,
    tight_spread_cents: float = 2.0,
) -> dict[str, str]:
    """Classify execution/liquidity tier from volume (or depth) and spread in cents."""
    vol = float(volume or 0.0)
    is_high_vol = vol >= high_vol_threshold
    is_tight = market_width_cents is not None and float(market_width_cents) <= tight_spread_cents

    if is_high_vol and is_tight:
        return {
            "volume_tier": HIGH_LIQ,
            "execution_note": "High volume + tight spread (<=2c); safe for taker entries or hedges.",
        }
    if (not is_high_vol) and is_tight:
        return {
            "volume_tier": MM_QUOTED,
            "execution_note": "Tight MM-quoted spread (<=2c) despite low volume; check fillable depth before sizing.",
        }
    if is_high_vol and (not is_tight):
        return {
            "volume_tier": WIDE_HIGH_VOL,
            "execution_note": "High volume but wide spread (>2c); prefer resting limit (maker) orders.",
        }
    return {
        "volume_tier": THIN_MAKER_ONLY,
        "execution_note": "Low volume & wide/missing spread; never cross the ask - use resting limit orders only.",
    }


if __name__ == "__main__":
    # Self-test against live Dec 20/21 scan cases + synthetic checks
    cases = [
        ("Merrimack vs Maine (Dec 20 fake +61.53% bug)", dict(
            category="sports", market_kind="moneyline_2way", net_roi_pct=61.53,
            kalshi_yes_team="Maine", kalshi_no_team="Merrimack", kalshi_side="yes",
            kalshi_bid=0.28, kalshi_ask=0.30,
            pm_yes_team="Merrimack", pm_no_team="Maine", pm_side="no",
            pm_bid=0.29, pm_ask=0.30, matched_contracts=333.33,
        )),
        ("Le Moyne vs Notre Dame (-0.09% tight hold)", dict(
            category="sports", market_kind="moneyline_2way", net_roi_pct=-0.09,
            kalshi_yes_team="Le Moyne", kalshi_no_team="Notre Dame", kalshi_side="yes",
            kalshi_bid=None, kalshi_ask=0.01,
            pm_yes_team="Le Moyne", pm_no_team="Notre Dame", pm_side="no",
            pm_bid=0.98, pm_ask=0.99, matched_contracts=101.01,
        )),
        ("ANA vs EDM (-1.10% live NHL low-hold)", dict(
            category="sports", market_kind="moneyline_2way", net_roi_pct=-1.10,
            kalshi_yes_team="Anaheim Ducks", kalshi_no_team="Edmonton Oilers", kalshi_side="no",
            kalshi_bid=0.30, kalshi_ask=0.31,
            pm_yes_team="Anaheim Ducks", pm_no_team="Edmonton Oilers", pm_side="yes",
            pm_bid=0.68, pm_ask=0.69, matched_contracts=101.01,
        )),
        ("Genuine +2.4% NBA arb (synthetic)", dict(
            category="sports", market_kind="moneyline_2way", net_roi_pct=2.40,
            kalshi_yes_team="Cleveland Cavaliers", kalshi_no_team="New York Knicks", kalshi_side="yes",
            kalshi_bid=0.58, kalshi_ask=0.59,
            pm_yes_team="Cleveland Cavaliers", pm_no_team="New York Knicks", pm_side="no",
            pm_bid=0.37, pm_ask=0.38, matched_contracts=150.0,
        )),
        ("3-way soccer unguarded trap", dict(
            category="sports", market_kind="moneyline_3way", net_roi_pct=3.50,
            kalshi_yes_team="Arsenal", kalshi_no_team="Not Arsenal", kalshi_side="yes",
            kalshi_bid=0.45, kalshi_ask=0.46,
            pm_yes_team="Chelsea", pm_no_team="Not Chelsea", pm_side="yes",
            pm_bid=0.49, pm_ask=0.50, matched_contracts=100.0,
        )),
        ("BTC 15m single-venue bucket", dict(
            category="crypto", market_kind="single_venue", net_roi_pct=4.5,
            kalshi_yes_team="BTC Up", kalshi_no_team="BTC Down", kalshi_side="yes",
            kalshi_bid=0.45, kalshi_ask=0.46,
            pm_yes_team=None, pm_no_team=None, pm_side="yes",
            pm_bid=None, pm_ask=None, matched_contracts=500.0,
        )),
    ]
    for name, kwargs in cases:
        res = classify_opportunity(**kwargs)
        print(f"[{res.classification:20s}] guaranteed={str(res.guaranteed_profit):5s} | {name} -> {res.reasons[0]}")
