"""Single source of truth for Kalshi v2 & Polymarket US fee and rebate math.

Used across hedge calculators, dip simulators/backtesters, ops status, smart
order routing, and the paper market-maker desk so maker/taker P/L is never
overstated by hardcoded $0.00 maker-fee assumptions.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from typing import Any

PM_US_REBATE_EXPIRY_UTC = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
PM_US_REBATE_FRACTION = 0.70

KALSHI_BASE_TAKER_RATE = 0.07
KALSHI_BASE_MAKER_RATE = 0.0175
PM_US_BASE_TAKER_RATE = 0.0695

# Fallback policy used ONLY when live Kalshi /series/{ticker} metadata is not
# supplied (e.g. Monte Carlo sims or offline unit tests). Live scans always
# prefer the actual fee_type / fee_multiplier returned by Kalshi v2.
ZERO_MAKER_SERIES: frozenset[str] = frozenset({
    "KXBTCD",
    "KXBTC15M",
    "KXETHD",
    "KXETH15M",
    "KXSOLD",
    "KXSOL15M",
    "KXXRPD",
    "KXDOGED",
    "KXBNBD",
    "KXNCAAWBGAME",
    "KXMLBTOTAL",
    "KXMLBSPREAD",
    "KXMLBHR",
})

MAKER_FEE_175_SERIES: frozenset[str] = frozenset({
    "KXNBAGAME",
    "KXNBASPREAD",
    "KXNBATOTAL",
    "KXNBAPTS",
    "KXWNBAGAME",
    "KXNFLGAME",
    "KXNFLSPREAD",
    "KXNFLTOTAL",
    "KXNHLGAME",
    "KXNCAAMBGAME",
    "KXNCAAFGAME",
    "KXATPMATCH",
    "KXWTAMATCH",
    "KXEPLGAME",
    "KXLALIGAGAME",
    "KXUCLGAME",
    "KXMLBGAME",
})

_MAKER_FEE_PREFIXES = (
    "KXNBA",
    "KXWNBA",
    "KXNFL",
    "KXNHL",
    "KXNCAAMB",
    "KXNCAAF",
    "KXEPL",
    "KXLALIGA",
    "KXUCL",
    "KXATP",
    "KXWTA",
    "KXMLBGAME",
)


def get_pm_us_rebate_status(now_utc: datetime | None = None) -> tuple[bool, str]:
    """PMXN-2026-6 70% API taker rebate guard (auto-expires 2027-01-01T00:00:00Z)."""
    env_override = os.getenv("PM_US_REBATE_ACTIVE", "").strip().lower()
    if env_override == "true":
        return True, "PMXN-2026-6 70% API taker rebate active (PM_US_REBATE_ACTIVE=true override)."
    if env_override == "false":
        return False, "PMXN-2026-6 70% API taker rebate disabled (PM_US_REBATE_ACTIVE=false override)."
    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    if now_dt < PM_US_REBATE_EXPIRY_UTC:
        return True, "PMXN-2026-6 70% API taker rebate active until 2027-01-01T00:00:00Z."
    return False, "PMXN-2026-6 70% API taker rebate expired on 2027-01-01T00:00:00Z; full taker fee applied."


def get_pm_us_maker_fee_mult() -> float:
    """Configurable Polymarket US maker fee multiplier (default 0.0)."""
    raw = os.getenv("PM_US_MAKER_FEE_MULT", "0.0").strip()
    try:
        return max(0.0, min(0.1, float(raw)))
    except ValueError:
        return 0.0


def infer_series_maker_fee(series_or_ticker: str | None) -> bool:
    """Infer whether a Kalshi series charges quadratic maker fees when live metadata is unavailable."""
    if not series_or_ticker:
        return False
    ser = series_or_ticker.strip().upper().split("-", 1)[0]
    if ser in ZERO_MAKER_SERIES:
        return False
    if ser in MAKER_FEE_175_SERIES:
        return True
    return any(ser.startswith(pfx) for pfx in _MAKER_FEE_PREFIXES)


def kalshi_taker_fee_usd(
    contracts: float,
    price: float,
    fee_multiplier: float = 1.0,
) -> float:
    """Kalshi v2 taker fee: ceil(0.07 * mult * C * p * (1 - p) * 100) / 100."""
    if contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    mult = max(0.0, float(fee_multiplier))
    return math.ceil(KALSHI_BASE_TAKER_RATE * mult * contracts * price * (1.0 - price) * 100.0 - 1e-12) / 100.0


def kalshi_maker_fee_usd(
    contracts: float,
    price: float,
    fee_multiplier: float = 1.0,
    has_maker_fee: bool = False,
) -> float:
    """Kalshi v2 maker fee: 0.0175 * mult * C * p * (1 - p) on maker-fee series."""
    if not has_maker_fee or contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    mult = max(0.0, float(fee_multiplier))
    return round(KALSHI_BASE_MAKER_RATE * mult * contracts * price * (1.0 - price), 6)


def pm_us_taker_fee_usd(
    contracts: float,
    price: float,
    now_utc: datetime | None = None,
) -> float:
    """Polymarket US taker fee with PMXN-2026-6 70% rebate guard."""
    if contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    base = PM_US_BASE_TAKER_RATE * contracts * price * (1.0 - price)
    rebate_active, _ = get_pm_us_rebate_status(now_utc)
    eff = base * (1.0 - PM_US_REBATE_FRACTION) if rebate_active else base
    return round(eff, 4)


def pm_us_maker_fee_usd(contracts: float, price: float) -> float:
    """Polymarket US maker fee ($0 default; honors PM_US_MAKER_FEE_MULT override)."""
    if contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    mult = get_pm_us_maker_fee_mult()
    if mult <= 0.0:
        return 0.0
    return round(mult * contracts * price * (1.0 - price), 6)


def compute_venue_fee_usd(
    venue: str,
    contracts: float,
    price: float,
    fee_mode: str = "taker",
    *,
    fee_multiplier: float = 1.0,
    has_maker_fee: bool | None = None,
    series: str | None = None,
    now_utc: datetime | None = None,
) -> float:
    """Unified fee calculation for Kalshi v2 and Polymarket US (maker & taker)."""
    if contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    ven = (venue or "kalshi").strip().lower()
    mode = (fee_mode or "taker").strip().lower()
    if ven in ("polymarket_us", "pm_us", "polymarket"):
        if mode == "maker":
            return pm_us_maker_fee_usd(contracts, price)
        return pm_us_taker_fee_usd(contracts, price, now_utc=now_utc)

    # Default: Kalshi v2
    if mode == "maker":
        maker_flag = infer_series_maker_fee(series) if has_maker_fee is None else bool(has_maker_fee)
        return kalshi_maker_fee_usd(contracts, price, fee_multiplier=fee_multiplier, has_maker_fee=maker_flag)
    return kalshi_taker_fee_usd(contracts, price, fee_multiplier=fee_multiplier)


def fee_meta_summary(
    series: str | None = None,
    fee_info: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compact fee-assumption metadata payload for API responses."""
    rebate_active, rebate_note = get_pm_us_rebate_status(now_utc)
    if fee_info:
        has_mf = bool(fee_info.get("has_maker_fee"))
        mult = float(fee_info.get("fee_multiplier") or 1.0)
        fee_type = str(fee_info.get("fee_type") or "unknown")
    else:
        has_mf = infer_series_maker_fee(series)
        mult = 1.0
        fee_type = "quadratic_with_maker_fees_inferred" if has_mf else "quadratic_zero_maker_inferred"
    return {
        "series": (series or "").strip().upper() or None,
        "fee_type": fee_type,
        "fee_multiplier": mult,
        "has_maker_fee": has_mf,
        "pm_us_rebate_active": rebate_active,
        "pm_us_rebate_note": rebate_note,
        "pm_us_maker_fee_mult": get_pm_us_maker_fee_mult(),
    }
