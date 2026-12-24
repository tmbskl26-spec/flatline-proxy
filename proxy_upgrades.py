"""
FlatLine Pro — $0 Backend Upgrade Router v8.3 (proxy_upgrades_v8_3.py)
Drop-in FastAPI APIRouter for tmbskl26-spec/flatline-proxy.

Compliance & Guardrails:
  - Texas / US venues ONLY:
      * Polymarket US public API: https://gateway.polymarket.us
        (NEVER international gamma-api.polymarket.com / clob.polymarket.com)
      * Kalshi v2 public API: https://api.elections.kalshi.com/trade-api/v2
  - Strictly NO parlays, combos, SGPs, or multi-leg markets (blocks KXMVECROSSCATEGORY).
  - $0 compatible: no database, no paid SDKs, zero hardcoded API keys.
  - Preserves EXECUTION_MODE=paper and KALSHI_USE_DEMO=true defaults.

Mount in proxy_server.py:
    from proxy_upgrades import router as upgrades_router
    app.include_router(upgrades_router)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import math
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from arb_side_guard_v8_4 import classify_opportunity, classify_volume_tier

router = APIRouter(tags=["flatline-upgrades"])

# ---------------------------------------------------------------------------
# Constants & Environment Configuration (Zero Hardcoded Secrets)
# ---------------------------------------------------------------------------

POLYMARKET_US_BASE = "https://gateway.polymarket.us/v1"
KALSHI_PROD_READ_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
ODDS_API_BASE = "https://api.the-odds-api.com/v4"
SHARP_API_BASE = "https://api.sharpapi.io/api/v1"

# Kalshi v2 2026 compliance:
# Legacy /portfolio/orders returns 410 Gone. Any future live execution (only when
# explicitly approved out of EXECUTION_MODE=paper) MUST use Ed25519-signed requests
# against /portfolio/events/orders.
KALSHI_V2_ORDERS_PATH = "/portfolio/events/orders"

# Polymarket US PMXN-2026-6: 70% API taker rebate expires 2027-01-01T00:00:00Z
PM_US_REBATE_EXPIRY_UTC = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
PM_US_REBATE_FRACTION = 0.70

EXECUTION_MODE = os.getenv("EXECUTION_MODE", "paper").lower()
KALSHI_USE_DEMO = os.getenv("KALSHI_USE_DEMO", "true").lower() == "true"

HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.0"}

_UPGRADES_CLIENT: Optional[httpx.AsyncClient] = None
_UPGRADES_LIMITS = httpx.Limits(max_keepalive_connections=30, max_connections=80, keepalive_expiry=30.0)


def _get_upgrades_client() -> httpx.AsyncClient:
    global _UPGRADES_CLIENT
    if _UPGRADES_CLIENT is None or _UPGRADES_CLIENT.is_closed:
        _UPGRADES_CLIENT = httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, limits=_UPGRADES_LIMITS)
    return _UPGRADES_CLIENT

# Blocked parlay / multi-leg combo identifiers (strict US/Texas single-market rule)
BLOCKED_TICKER_PATTERNS = re.compile(
    r"(KXMVECROSSCATEGORY|KXMVE|MULTI|COMBO|PARLAY|SGP|SAME[-_]?GAME)",
    re.IGNORECASE,
)

ESPN_SPORT_PATHS: dict[str, str] = {
    "nba": "basketball/nba",
    "wnba": "basketball/wnba",
    "cbb": "basketball/mens-college-basketball",
    "ncaab": "basketball/mens-college-basketball",
    "ncaaw": "basketball/womens-college-basketball",
    "nfl": "football/nfl",
    "cfb": "football/college-football",
    "ncaaf": "football/college-football",
    "nhl": "hockey/nhl",
    "mlb": "baseball/mlb",
    "soccer": "soccer/eng.1",
    "epl": "soccer/eng.1",
    "mls": "soccer/usa.1",
    "ucl": "soccer/uefa.champions",
    "tennis": "tennis/atp",
    "atp": "tennis/atp",
    "wta": "tennis/wta",
}

INJURY_KILL_STATUSES = {"out", "doubtful", "suspended", "inactive", "ruled out", "ir"}
INJURY_WARN_STATUSES = {"questionable", "game-time decision", "gtd", "day-to-day"}


# ---------------------------------------------------------------------------
# Exact 2026 Fee Models
# ---------------------------------------------------------------------------

def kalshi_taker_fee_usd(contracts: float, price: float) -> float:
    """Kalshi 2026 taker fee: ceil(0.07 * C * P * (1 - P)) rounded up to nearest cent."""
    if contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    raw = 0.07 * contracts * price * (1.0 - price)
    return math.ceil(raw * 100.0 - 1e-12) / 100.0


def get_pm_us_rebate_status(now_utc: Optional[datetime] = None) -> tuple[bool, str]:
    """
    PMXN-2026-6 70% API taker rebate expiration guard.
    Turns OFF automatically starting 2027-01-01T00:00:00Z unless PM_US_REBATE_ACTIVE=true.
    """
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


def polymarket_us_fee_usd(
    contracts: float,
    price: float,
    liquidity: Literal["taker", "maker"] = "taker",
    now_utc: Optional[datetime] = None,
) -> float:
    """
    Polymarket US 2026 fee:
      - maker: 0%
      - taker: 0.0695 * C * p * (1 - p), reduced by 70% only while PMXN-2026-6 rebate is active.
    """
    if liquidity == "maker" or contracts <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    base_fee = 0.0695 * contracts * price * (1.0 - price)
    rebate_active, _ = get_pm_us_rebate_status(now_utc)
    eff_fee = base_fee * (1.0 - PM_US_REBATE_FRACTION) if rebate_active else base_fee
    return round(eff_fee, 6)


def compute_fee_usd(
    venue: Literal["kalshi", "polymarket_us"],
    contracts: float,
    price: float,
    liquidity: Literal["taker", "maker"] = "taker",
) -> float:
    if venue == "kalshi":
        return kalshi_taker_fee_usd(contracts, price)
    return polymarket_us_fee_usd(contracts, price, liquidity=liquidity)


def is_blocked_combo(identifier: str, title: str = "") -> bool:
    """Rejects parlays, SGPs, cross-category combos, and multi-leg tickers."""
    return bool(BLOCKED_TICKER_PATTERNS.search(f"{identifier} {title}"))


# ---------------------------------------------------------------------------
# Order-Book Parsers & Ask-Level Walker
# ---------------------------------------------------------------------------

def _to_price_prob(val: Any) -> float:
    """Normalize cent (0..100) or probability/dollar (0..1) price into (0..1)."""
    p = float(val)
    if p > 1.0:
        p = p / 100.0
    return round(max(0.0, min(1.0, p)), 6)


def parse_kalshi_asks(payload: dict[str, Any], side: Literal["yes", "no"]) -> tuple[list[tuple[float, float]], Optional[float]]:
    """
    Parse Kalshi v2 orderbook response into sorted ask levels [(price_prob, contracts), ...].
    Kalshi returns bids only; binary reciprocity gives:
      - YES ask price = 1.00 - NO bid price
      - NO ask price  = 1.00 - YES bid price
    Supports both legacy `orderbook` (cents) and `orderbook_fp` (dollar strings).
    """
    # Prefer fixed-point decimal orderbook_fp when both are present (2026 Kalshi v2 format)
    ob = payload.get("orderbook_fp") or payload.get("orderbook") or payload
    opp_key = "no" if side == "yes" else "yes"
    own_key = "yes" if side == "yes" else "no"

    opp_levels = ob.get(f"{opp_key}_dollars") or ob.get(opp_key) or []
    own_levels = ob.get(f"{own_key}_dollars") or ob.get(own_key) or []

    asks: list[tuple[float, float]] = []
    for lvl in opp_levels:
        if isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            bid_p = _to_price_prob(lvl[0])
            qty = float(lvl[1])
        elif isinstance(lvl, dict):
            bid_p = _to_price_prob(lvl.get("price", 0))
            qty = float(lvl.get("quantity", lvl.get("count", lvl.get("size", 0))))
        else:
            continue
        if qty > 0 and 0.0 < bid_p < 1.0:
            ask_p = round(1.0 - bid_p, 6)
            asks.append((ask_p, qty))

    best_bid: Optional[float] = None
    own_bids: list[float] = []
    for lvl in own_levels:
        if isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            own_bids.append(_to_price_prob(lvl[0]))
        elif isinstance(lvl, dict):
            own_bids.append(_to_price_prob(lvl.get("price", 0)))
    if own_bids:
        best_bid = max(own_bids)

    asks.sort(key=lambda x: x[0])
    return asks, best_bid


def parse_polymarket_us_asks(payload: dict[str, Any], side: Literal["yes", "no"]) -> tuple[list[tuple[float, float]], Optional[float]]:
    """
    Parse Polymarket US gateway book JSON into sorted ask levels [(price_prob, contracts), ...].
    Handles common gateway.polymarket.us book envelopes defensively.
    """
    root = payload.get("marketData") or payload.get("book") or payload

    def _extract_levels(raw_list: Any) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        if not isinstance(raw_list, list):
            return out
        for lvl in raw_list:
            if isinstance(lvl, dict):
                px_obj = lvl.get("px", lvl.get("price", 0))
                if isinstance(px_obj, dict):
                    px_val = px_obj.get("value", 0)
                else:
                    px_val = px_obj
                qty_val = lvl.get("qty", lvl.get("size", lvl.get("shares", 0)))
                p = _to_price_prob(px_val)
                q = float(qty_val)
            elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
                p = _to_price_prob(lvl[0])
                q = float(lvl[1])
            else:
                continue
            if q > 0 and 0.0 < p < 1.0:
                out.append((p, q))
        return out

    offers = _extract_levels(root.get("offers") or root.get("asks") or [])
    bids = _extract_levels(root.get("bids") or [])

    if side == "yes":
        asks = sorted(offers, key=lambda x: x[0])
        best_bid = max((b[0] for b in bids), default=None)
    else:
        # Reciprocal NO ask = 1 - YES bid
        asks = sorted(((round(1.0 - b[0], 6), b[1]) for b in bids), key=lambda x: x[0])
        best_bid = max((round(1.0 - o[0], 6) for o in offers), default=None)

    return asks, best_bid


def walk_ask_book(
    asks: list[tuple[float, float]],
    venue: Literal["kalshi", "polymarket_us"],
    target_stake_usd: float,
    liquidity: Literal["taker", "maker"] = "taker",
    best_bid: Optional[float] = None,
) -> dict[str, Any]:
    """
    Walk ask levels to compute exact max fillable stake ($), VWAP fill price,
    slippage (cents), total fees ($), and net ROI % if contract settles at $1.00.
    """
    if not asks:
        return {
            "venue": venue,
            "levels_available": 0,
            "best_bid": best_bid,
            "best_ask": None,
            "spread_cents": None,
            "total_book_depth_usd": 0.0,
            "max_fillable_stake_usd": 0.0,
            "filled_contracts": 0.0,
            "vwap_price": None,
            "slippage_cents": 0.0,
            "total_fee_usd": 0.0,
            "effective_cost_per_contract": None,
            "true_net_roi_pct": None,
            "filled_target": False,
        }

    best_ask = asks[0][0]
    spread_cents = round((best_ask - best_bid) * 100.0, 2) if best_bid is not None else None
    total_depth_usd = sum(p * q for p, q in asks)

    remaining_usd = max(0.0, target_stake_usd)
    filled_contracts = 0.0
    spent_gross = 0.0
    levels_used = 0

    for price, qty in asks:
        if remaining_usd <= 1e-9:
            break
        level_cost = price * qty
        if level_cost <= remaining_usd:
            filled_contracts += qty
            spent_gross += level_cost
            remaining_usd -= level_cost
            levels_used += 1
        else:
            partial_qty = remaining_usd / price
            filled_contracts += partial_qty
            spent_gross += remaining_usd
            remaining_usd = 0.0
            levels_used += 1

    if filled_contracts <= 0:
        return {
            "venue": venue,
            "levels_available": len(asks),
            "best_bid": best_bid,
            "best_ask": round(best_ask, 4),
            "spread_cents": spread_cents,
            "total_book_depth_usd": round(total_depth_usd, 2),
            "max_fillable_stake_usd": 0.0,
            "filled_contracts": 0.0,
            "vwap_price": None,
            "slippage_cents": 0.0,
            "total_fee_usd": 0.0,
            "effective_cost_per_contract": None,
            "true_net_roi_pct": None,
            "filled_target": False,
        }

    vwap = spent_gross / filled_contracts
    fee_usd = compute_fee_usd(venue, filled_contracts, vwap, liquidity=liquidity)
    net_cost = spent_gross + fee_usd
    eff_price = net_cost / filled_contracts
    slippage_cents = round((vwap - best_ask) * 100.0, 2)
    true_net_roi_pct = round(((1.0 - eff_price) / eff_price) * 100.0, 2) if eff_price > 0 else 0.0

    return {
        "venue": venue,
        "levels_available": len(asks),
        "levels_used": levels_used,
        "best_bid": round(best_bid, 4) if best_bid is not None else None,
        "best_ask": round(best_ask, 4),
        "spread_cents": spread_cents,
        "total_book_depth_usd": round(total_depth_usd, 2),
        "max_fillable_stake_usd": round(spent_gross, 2),
        "filled_contracts": round(filled_contracts, 2),
        "vwap_price": round(vwap, 4),
        "slippage_cents": slippage_cents,
        "total_fee_usd": round(fee_usd, 4),
        "effective_cost_per_contract": round(eff_price, 4),
        "true_net_roi_pct": true_net_roi_pct,
        "filled_target": remaining_usd <= 0.01,
    }


def _stability_and_risk_score(book_stats: dict[str, Any], target_stake_usd: float) -> tuple[float, int]:
    """
    Compute (liquidity_score 1..10, fill_risk_score 1..10) from depth and spread.
    Lower fill_risk = safer leg to fill second; higher fill_risk = bet first!
    """
    depth = float(book_stats.get("total_book_depth_usd") or 0.0)
    spread = book_stats.get("spread_cents")
    spread_val = float(spread) if spread is not None else 8.0
    slippage = float(book_stats.get("slippage_cents") or 0.0)

    # Liquidity score (depth ratio vs target stake + tightness bonus)
    ratio = depth / max(target_stake_usd, 1.0)
    liq = min(10.0, max(1.0, 2.0 + math.log1p(ratio) * 2.2 - spread_val * 0.18))

    # Fill risk (1 = rock solid, 10 = thin/wide/slippage-heavy)
    risk = 1.0
    if ratio < 1.0:
        risk += 4.0
    elif ratio < 2.5:
        risk += 2.0
    risk += min(3.0, spread_val * 0.35)
    risk += min(2.0, slippage * 0.5)
    return round(liq, 1), int(max(1, min(10, round(risk))))


async def fetch_polymarket_us_book(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    url = f"{POLYMARKET_US_BASE}/markets/{slug}/book"
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.json()


async def fetch_kalshi_book(client: httpx.AsyncClient, ticker: str, depth: int = 25) -> dict[str, Any]:
    url = f"{KALSHI_PROD_READ_BASE}/markets/{ticker}/orderbook"
    resp = await client.get(url, params={"depth": depth})
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# UPGRADE 1: /book/check — Order-Book Depth & True Fill Sizing
# ---------------------------------------------------------------------------

class BookCheckRequest(BaseModel):
    stake_usd: float = Field(default=100.0, gt=0, description="Target stake in USD")
    polymarket_slug: Optional[str] = Field(default=None, description="Polymarket US market slug")
    polymarket_side: Literal["yes", "no"] = "yes"
    polymarket_liquidity: Literal["taker", "maker"] = "taker"
    kalshi_ticker: Optional[str] = Field(default=None, description="Kalshi v2 market ticker")
    kalshi_side: Literal["yes", "no"] = "no"
    kalshi_liquidity: Literal["taker", "maker"] = "taker"


async def _evaluate_book_check(req: BookCheckRequest) -> dict[str, Any]:
    if not req.polymarket_slug and not req.kalshi_ticker:
        raise HTTPException(
            status_code=400,
            detail="Provide at least one of polymarket_slug or kalshi_ticker.",
        )

    for ident in (req.polymarket_slug, req.kalshi_ticker):
        if ident and is_blocked_combo(ident):
            raise HTTPException(
                status_code=400,
                detail=f"Blocked parlay/combo market '{ident}'. Single markets only.",
            )

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}

    client = _get_upgrades_client()
    if True:
        tasks: dict[str, Any] = {}
        if req.polymarket_slug:
            tasks["polymarket_us"] = fetch_polymarket_us_book(client, req.polymarket_slug)
        if req.kalshi_ticker:
            tasks["kalshi"] = fetch_kalshi_book(client, req.kalshi_ticker)

        responses = await asyncio.gather(*tasks.values(), return_exceptions=True)
        for name, res in zip(tasks.keys(), responses):
            if isinstance(res, Exception):
                errors[name] = str(res)
                continue
            if name == "polymarket_us":
                asks, best_bid = parse_polymarket_us_asks(res, req.polymarket_side)
                stats = walk_ask_book(asks, "polymarket_us", req.stake_usd, req.polymarket_liquidity, best_bid)
                stats["slug"] = req.polymarket_slug
                stats["side"] = req.polymarket_side
                stats["liquidity"] = req.polymarket_liquidity
                liq_s, risk_s = _stability_and_risk_score(stats, req.stake_usd)
                stats["liquidity_score"] = liq_s
                stats["fill_risk_score"] = risk_s
                results["polymarket_us"] = stats
            else:
                asks, best_bid = parse_kalshi_asks(res, req.kalshi_side)
                stats = walk_ask_book(asks, "kalshi", req.stake_usd, req.kalshi_liquidity, best_bid)
                stats["ticker"] = req.kalshi_ticker
                stats["side"] = req.kalshi_side
                stats["liquidity"] = req.kalshi_liquidity
                liq_s, risk_s = _stability_and_risk_score(stats, req.stake_usd)
                stats["liquidity_score"] = liq_s
                stats["fill_risk_score"] = risk_s
                results["kalshi"] = stats

    # Combined cross-venue arb check when both venues present
    combined_arb = None
    if "polymarket_us" in results and "kalshi" in results:
        pm = results["polymarket_us"]
        ka = results["kalshi"]
        if pm["vwap_price"] is not None and ka["vwap_price"] is not None:
            matched_contracts = min(pm["filled_contracts"], ka["filled_contracts"])
            pm_fee = compute_fee_usd("polymarket_us", matched_contracts, pm["vwap_price"], req.polymarket_liquidity)
            ka_fee = compute_fee_usd("kalshi", matched_contracts, ka["vwap_price"], req.kalshi_liquidity)
            total_cost = matched_contracts * (pm["vwap_price"] + ka["vwap_price"]) + pm_fee + ka_fee
            guaranteed_payout = matched_contracts * 1.0
            net_profit = guaranteed_payout - total_cost
            net_roi = (net_profit / total_cost) * 100.0 if total_cost > 0 else 0.0

            # Bet the thinner / higher-risk leg FIRST to avoid legging out
            bet_first = (
                "polymarket_us"
                if (pm["fill_risk_score"], -pm["total_book_depth_usd"])
                >= (ka["fill_risk_score"], -ka["total_book_depth_usd"])
                else "kalshi"
            )
            combined_arb = {
                "matched_contracts": round(matched_contracts, 2),
                "total_cost_usd": round(total_cost, 2),
                "guaranteed_payout_usd": round(guaranteed_payout, 2),
                "total_fees_usd": round(pm_fee + ka_fee, 4),
                "net_profit_usd": round(net_profit, 2),
                "net_roi_pct": round(net_roi, 2),
                "is_profitable_arb": net_profit > 0,
                "bet_first": bet_first,
                "bet_first_reason": (
                    f"{bet_first} has higher fill-risk / thinner depth "
                    f"(PM risk={pm['fill_risk_score']}, depth=${pm['total_book_depth_usd']} vs "
                    f"Kalshi risk={ka['fill_risk_score']}, depth=${ka['total_book_depth_usd']})"
                ),
            }

    return {
        "execution_mode": EXECUTION_MODE,
        "kalshi_use_demo": KALSHI_USE_DEMO,
        "target_stake_usd": req.stake_usd,
        "venues": results,
        "combined_arb": combined_arb,
        "errors": errors,
        "timestamp": int(time.time()),
    }


@router.get("/book/check")
async def book_check_get(
    stake_usd: float = Query(100.0, gt=0),
    polymarket_slug: Optional[str] = Query(None),
    polymarket_side: Literal["yes", "no"] = Query("yes"),
    polymarket_liquidity: Literal["taker", "maker"] = Query("taker"),
    kalshi_ticker: Optional[str] = Query(None),
    kalshi_side: Literal["yes", "no"] = Query("no"),
    kalshi_liquidity: Literal["taker", "maker"] = Query("taker"),
) -> dict[str, Any]:
    return await _evaluate_book_check(
        BookCheckRequest(
            stake_usd=stake_usd,
            polymarket_slug=polymarket_slug,
            polymarket_side=polymarket_side,
            polymarket_liquidity=polymarket_liquidity,
            kalshi_ticker=kalshi_ticker,
            kalshi_side=kalshi_side,
            kalshi_liquidity=kalshi_liquidity,
        )
    )


@router.post("/book/check")
async def book_check_post(req: BookCheckRequest) -> dict[str, Any]:
    return await _evaluate_book_check(req)


# ---------------------------------------------------------------------------
# UPGRADE 2: Enhanced /arbs — Multi-Category Matcher + Fill-Risk Leg Ordering
# ---------------------------------------------------------------------------

KALSHI_SERIES_BY_CATEGORY: dict[str, list[str]] = {
    "sports": [
        "KXNBAGAME", "KXNFLGAME", "KXNCAAMBGAME", "KXNCAAFGAME", "KXNHLGAME",
        "KXEPLGAME", "KXUCLGAME", "KXMLSGAME", "KXSERIEAGAME", "KXLALIGAGAME",
        "KXATPMATCH", "KXWTAMATCH",
    ],
    "crypto": ["KXBTC15M", "KXBTC", "KXBTCD", "KXETH", "KXETHD", "KXSOL", "KXSOLD", "KXXRP", "KXDOGE"],
    "finance": ["KXINX", "KXNASDAQ100", "KXFED", "KXCPI"],
}

KALSHI_SPREAD_TOTAL_SERIES: dict[str, str] = {
    "KXNBASPREAD": "nba", "KXNBATOTAL": "nba",
    "KXNFLSPREAD": "nfl", "KXNFLTOTAL": "nfl",
    "KXNCAAFSPREAD": "cfb", "KXNCAAFTOTAL": "cfb",
    "KXNHLSPREAD": "nhl", "KXNHLTOTAL": "nhl",
    "KXNCAAMBSPREAD": "cbb", "KXNCAAMBTOTAL": "cbb",
}

_STOPWORDS = {
    "will", "who", "the", "to", "win", "wins", "beat", "in", "on", "of", "a", "an", "for",
    "by", "or", "and", "vs", "game", "match", "today", "tonight", "upcoming",
    "basketball", "football", "hockey", "baseball", "soccer", "tennis",
    "2026", "2027", "market", "event", "yes", "no", "over", "under", "more", "than",
    "total", "score", "scored", "points", "goals",
}

_FINANCE_KEYWORDS = re.compile(
    r"(s&p|sp500|nasdaq|dow jones|fed |fomc|interest rate|inflation|cpi|gdp|payroll|stock|tariff|recession|treasury|earnings)",
    re.IGNORECASE,
)
_CRYPTO_KEYWORDS = re.compile(
    r"(bitcoin|btc|ethereum|eth|solana|sol|xrp|ripple|dogecoin|doge|crypto|coinbase|microstrategy)",
    re.IGNORECASE,
)
_SPORTS_KEYWORDS = re.compile(
    r"(nba|nfl|cbb|ncaab|ncaaf|cfb|nhl|mlb|ufc|atp|wta|epl|mls|ucl|lakers|celtics|chiefs|bills|eagles|vs\.? )",
    re.IGNORECASE,
)


def _tokenize_title(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {w for w in words if len(w) > 1 and w not in _STOPWORDS}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _classify_pm_category(raw_cat: str, slug: str, title: str) -> Optional[str]:
    cat = (raw_cat or "").strip().lower()
    if cat in {"crypto", "cryptocurrency"}:
        return "crypto"
    if cat in {"finance", "financials", "macro", "economics", "business", "stocks", "companies"}:
        return "finance"
    if cat == "sports":
        return "sports"
    hay = f"{slug} {title}"
    if _CRYPTO_KEYWORDS.search(hay):
        return "crypto"
    if _FINANCE_KEYWORDS.search(hay):
        return "finance"
    if _SPORTS_KEYWORDS.search(hay):
        return "sports"
    return None


def _detect_sports_league(ident: str, title: str) -> Optional[str]:
    s = f"{ident} {title}".lower()
    if "kxnbagame" in s or "-nba-" in s or " nba " in s:
        return "nba"
    if "kxnflgame" in s or "-nfl-" in s or " nfl " in s:
        return "nfl"
    if "kxncaambgame" in s or "-cbb-" in s or "-ncaamb-" in s or "college basketball" in s:
        return "cbb"
    if "kxnhlgame" in s or "-nhl-" in s or " nhl " in s:
        return "nhl"
    if "kxmlb" in s or "-mlb-" in s or " mlb " in s:
        return "mlb"
    return None


def _is_futures_market(ident: str, title: str) -> bool:
    s = f"{ident} {title}".lower()
    return any(k in s for k in ("-wins-", "champion", "champ", "mvp", "playoff", "division", "super bowl", "finals"))


_MONTH_MAP = {
    "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
    "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
}

_LEAGUE_PREFIX_MAP = {
    "KXNBAGAME": "nba",
    "KXNFLGAME": "nfl",
    "KXNHLGAME": "nhl",
    "KXNCAAMBGAME": "cbb",
    "KXNCAAFGAME": "cfb",
    "KXEPLGAME": "epl",
    "KXUCLGAME": "ucl",
    "KXMLSGAME": "mls",
    "KXSERIEAGAME": "sea",
    "KXLALIGAGAME": "lal",
    "KXATPMATCH": "atp",
    "KXWTAMATCH": "wta",
}

_SOCCER_LEAGUES = {"epl", "ucl", "mls", "sea", "lal", "bun", "lig1"}
_TENNIS_LEAGUES = {"atp", "wta"}

_TEAM_CODE_ALIASES: dict[str, str] = {
    "la": "lal", "lakers": "lal", "clippers": "lac", "gs": "gsw", "gsw": "gsw",
    "ny": "nyk", "knicks": "nyk", "bkn": "bkn", "nets": "bkn", "okc": "okc",
    "no": "nop", "nop": "nop", "sa": "sas", "sas": "sas", "phx": "phx", "pho": "phx",
    "utah": "uta", "wsh": "was", "was": "was",
}


def _is_three_way_soccer_event(markets: list[dict[str, Any]]) -> bool:
    """Detect whether a Polymarket US or Kalshi event is a 3-way (Win/Draw/Win) market."""
    for m in markets:
        slug_or_tk = str(m.get("slug") or m.get("ticker") or "").lower()
        sub = str(m.get("yes_sub_title") or m.get("title") or m.get("question") or "").lower()
        if re.search(r"(?:^|-)draw(?:-|$)|(?:^|-)tie(?:-|$)", slug_or_tk) or sub in {"draw", "tie"}:
            return True
    return False


def _parse_line_number(text: str) -> Optional[float]:
    """Extract numeric spread/total line from strings like '70pt5', 'over 181.5 points', '22.5'."""
    if not text:
        return None
    s = text.lower().replace("pt", ".")
    m = re.search(r"(?:over|under|by over|more than|spread|total|[-_])\s*(\d+(?:\.\d+)?)", s)
    if not m:
        m = re.search(r"(\d+\.\d+|\d+)", s)
    if not m:
        return None
    try:
        return round(float(m.group(1)), 2)
    except ValueError:
        return None


def _parse_kalshi_spread_total(ticker: str, yes_sub_title: str, market_title: str) -> Optional[dict[str, Any]]:
    """Parse Kalshi spread/total market into structured spec."""
    tk_u = ticker.upper()
    sub = (yes_sub_title or market_title or "").strip()
    if "SPREAD" in tk_u:
        line = _parse_line_number(sub)
        if line is None:
            return None
        tail = tk_u.rsplit("-", 1)[-1]
        m_team = re.match(r"^([A-Z]+)", tail)
        team_hint = m_team.group(1).lower() if m_team else ""
        if not team_hint:
            return None
        return {"kind": "spread", "team_hint": team_hint, "line": line}
    if "TOTAL" in tk_u:
        line = _parse_line_number(sub)
        if line is None:
            return None
        return {"kind": "total", "team_hint": None, "line": line}
    return None


def _parse_pm_spread_total(slug: str, question: str) -> Optional[dict[str, Any]]:
    """Parse Polymarket US spread (`asc-...`) or total (`tsc-...`) market."""
    s = slug.lower()
    if s.startswith("tsc-") or "-total-" in s:
        m = re.search(r"-total-(\d+(?:pt\d+|\.\d+)?)", s)
        line = _parse_line_number(m.group(1) if m else question)
        if line is None:
            return None
        return {"kind": "total", "team_hint": None, "line": line}
    if s.startswith("asc-") or "-spread-" in s:
        m = re.search(r"-spread-([a-z]+)-(\d+(?:pt\d+|\.\d+)?)", s)
        if m:
            return {"kind": "spread", "team_hint": m.group(1), "line": _parse_line_number(m.group(2))}
        line = _parse_line_number(question)
        if line is None:
            return None
        m_team = re.search(r"-([a-z]{2,5})-\d+(?:pt\d+|\.\d+)?$", s)
        if not m_team:
            return None
        return {"kind": "spread", "team_hint": m_team.group(1), "line": line}
    return None


def _lines_match_strict(pm_spec: Optional[dict[str, Any]], ka_spec: Optional[dict[str, Any]]) -> bool:
    """Strictly require identical market kind, exact line (eps 1e-6), and matching team for spreads."""
    if not pm_spec or not ka_spec:
        return False
    if pm_spec["kind"] != ka_spec["kind"]:
        return False
    if abs(float(pm_spec["line"]) - float(ka_spec["line"])) >= 1e-6:
        return False
    if pm_spec["kind"] == "spread":
        pt = pm_spec.get("team_hint") or ""
        kt = ka_spec.get("team_hint") or ""
        if not pt or not kt:
            return False
        return pt.startswith(kt[:3]) or kt.startswith(pt[:3])
    return True


def _parse_kalshi_game_event(event_ticker: str, event_title: str) -> Optional[dict[str, str]]:
    """
    Parse Kalshi game event ticker across NBA, NFL, NHL, CBB, CFB, Soccer, and Tennis.
    """
    m = re.match(
        r"^(KX(?:NBA|NFL|NHL|NCAAMB|NCAAF|EPL|UCL|MLS|SERIEA|LALIGA)GAME|KX(?:ATP|WTA)MATCH)-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9]+)$",
        event_ticker.upper(),
    )
    if not m:
        return None
    series, yy, mon, dd, _teams = m.groups()
    mm = _MONTH_MAP.get(mon)
    if not mm:
        return None
    league = _LEAGUE_PREFIX_MAP.get(series)
    if not league:
        return None
    parts = re.split(r"\s+(?:vs\.?|at|@)\s+", event_title.strip(), maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        return None
    team_a = re.sub(r"\s+[LC]$", "", parts[0].strip())
    team_b = re.sub(r"\s+[LC]$", "", parts[1].strip())
    return {
        "series": series,
        "league": league,
        "date_iso": f"20{yy}-{mm}-{dd}",
        "event_ticker": event_ticker.upper(),
        "team_a_name": team_a,
        "team_b_name": team_b,
        "query": f"{team_a} {team_b}",
    }


def _slug_matches_kalshi_game(pm_ev_slug: str, pm_ev_title: str, ka_meta: dict[str, str]) -> bool:
    """
    Strict exact matcher: requires matching league prefix, exact YYYY-MM-DD date,
    and both team names appearing in the Polymarket US event title or slug.
    """
    slug_l = pm_ev_slug.lower()
    league = ka_meta["league"]
    valid_prefixes = [f"{league}-"]
    if league == "sea":
        valid_prefixes.extend(["seriea-", "ser-", "ita-"])
    elif league == "lal":
        valid_prefixes.extend(["laliga-", "esp-"])
    elif league in _TENNIS_LEAGUES:
        valid_prefixes.extend(["tennis-"])
    if not any(slug_l.startswith(p) for p in valid_prefixes):
        return False
    if ka_meta["date_iso"] not in slug_l:
        return False
    # Check team name/word overlap on event title
    hay = f"{slug_l} {pm_ev_title.lower()}"
    for raw_team in (ka_meta["team_a_name"], ka_meta["team_b_name"]):
        toks = [t for t in re.findall(r"[a-z]+", raw_team.lower()) if len(t) >= 3]
        if not toks:
            continue
        # Match either full first token (e.g. "portland"/"charlotte") or 3-letter prefix in slug
        code_hit = any(re.search(rf"-{t[:3]}(?:-|$)", slug_l) for t in toks)
        word_hit = any(t in hay for t in toks)
        if not (code_hit or word_hit):
            return False
    return True


def compute_kalshi_rate_limit_sleep(headers: Any, min_remaining: int = 2, max_sleep: float = 3.0) -> float:
    """
    Parse Kalshi X-RateLimit-Remaining and X-RateLimit-Reset response headers
    to pace subsequent requests smoothly before hitting HTTP 429.
    """
    if not headers:
        return 0.0
    rem_raw = headers.get("X-RateLimit-Remaining") or headers.get("x-ratelimit-remaining")
    rst_raw = headers.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset")
    try:
        rem = int(float(rem_raw)) if rem_raw is not None else 999
    except (TypeError, ValueError):
        return 0.0
    if rem > min_remaining:
        return 0.0
    if rst_raw is not None:
        try:
            rst = float(rst_raw)
            # Unix epoch seconds vs relative seconds
            wait_s = (rst - time.time()) if rst > 1_000_000_000 else rst
            return round(max(0.25, min(wait_s, max_sleep)), 3)
        except (TypeError, ValueError):
            pass
    return 0.5


# ---------------------------------------------------------------------------
# OddsJam-Calibrated Priority Scoring & Quarter-Kelly Sizing
# ---------------------------------------------------------------------------

def quarter_kelly_stake_pct(fair_prob: float, decimal_odds: float, fraction: float = 0.25, max_pct: float = 5.0) -> float:
    """Compute fractional Kelly stake % of bankroll (capped at 5% per pro risk rules)."""
    if fair_prob <= 0.0 or fair_prob >= 1.0 or decimal_odds <= 1.0:
        return 0.0
    b = decimal_odds - 1.0
    q = 1.0 - fair_prob
    full_kelly = (b * fair_prob - q) / b
    if full_kelly <= 0.0:
        return 0.0
    return round(min(max_pct, full_kelly * fraction * 100.0), 2)


def compute_priority_score(
    kind: str,
    net_roi_pct: Optional[float] = None,
    ev_roi_pct: Optional[float] = None,
    market_width_cents: Optional[float] = None,
    liquidity_score: Optional[float] = None,
    fill_risk_score: Optional[int] = None,
    is_protected: bool = False,
    injury_flag: Optional[str] = None,
    volume: float = 0.0,
) -> tuple[int, str]:
    """
    Rank opportunities 0-100 using pro +EV platform hierarchy:
      P1_ARB (90-100)    > Confirmed arb after exact 2026 fees (net_roi_pct > 0)
      P2_PLUS_EV (72-89) > Sharp devig +EV edge (ev_roi_pct >= 1.5%)
      P3_LOW_HOLD (55-71)> Near-zero hold cross-venue line (-2.0% <= net_roi_pct <= 0%)
      P4_PROP (35-54)    > Live single-game player prop (Kalshi v2)
      P5_GAME (20-34)    > Open single-game ML/spread/total without active edge
      P6_FUTURE (5-19)   > Season-long futures/leaders
    """
    kill = bool(injury_flag and "KILL_SWITCH" in injury_flag.upper())
    width = float(market_width_cents) if market_width_cents is not None else 12.0
    liq = float(liquidity_score) if liquidity_score is not None else 5.0
    risk = int(fill_risk_score) if fill_risk_score is not None else 5

    if net_roi_pct is not None and net_roi_pct > 0.0:
        tier = "P1_ARB"
        score = 90.0 + min(8.0, net_roi_pct * 1.4) + min(2.0, liq * 0.2) - max(0, risk - 5) * 0.8
    elif ev_roi_pct is not None and ev_roi_pct >= 1.5:
        tier = "P2_PLUS_EV"
        width_bonus = 4.0 if width <= 4.0 else (2.0 if width <= 8.0 else -2.0)
        score = 72.0 + min(12.0, ev_roi_pct * 1.6) + width_bonus
    elif net_roi_pct is not None and -2.0 <= net_roi_pct <= 0.0:
        tier = "P3_LOW_HOLD"
        score = 55.0 + (2.0 + net_roi_pct) * 6.5 + min(3.0, liq * 0.3)
    elif kind == "prop":
        tier = "P4_PROP"
        width_pts = 8.0 if width <= 4.0 else (5.0 if width <= 8.0 else (2.0 if width <= 15.0 else 0.0))
        vol_pts = min(6.0, math.log1p(max(0.0, volume)) * 0.85)
        prot_pts = 5.0 if is_protected else 0.0
        score = 35.0 + width_pts + vol_pts + prot_pts
    elif kind == "future":
        tier = "P6_FUTURE"
        score = 8.0 + min(10.0, liq * 1.0)
    else:
        tier = "P5_GAME"
        width_pts = 6.0 if width <= 4.0 else (3.0 if width <= 8.0 else 0.0)
        score = 22.0 + width_pts + min(6.0, liq * 0.6)

    if kill:
        score -= 30.0
    return int(max(1, min(100, round(score)))), tier


_ARBS_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_ARBS_CACHE_TTL_SECONDS = 20.0


@router.get("/arbs")
async def scan_arbs(
    category: Literal["all", "sports", "crypto", "finance"] = Query("all"),
    limit_per_series: int = Query(40, ge=5, le=100),
    pm_event_limit: int = Query(200, ge=25, le=300),
    stake_usd: float = Query(100.0, gt=0),
    min_net_roi_pct: float = Query(-2.0),
    min_match_score: float = Query(0.38, ge=0.2, le=1.0),
    max_game_searches: int = Query(50, ge=5, le=80),
    max_book_checks: int = Query(20, ge=1, le=50),
    include_spreads_totals: bool = Query(True),
) -> dict[str, Any]:
    """
    Targeted multi-category cross-venue scanner across US Sports, Crypto, and
    Finance/Stocks on Polymarket US + Kalshi v2 (strictly NO parlays/combos).

    v3 Upgrades:
      - Fetches Kalshi v2 /events?status=open&with_nested_markets=true by live
        series_ticker buckets (KXNBAGAME, KXNFLGAME, KXNCAAMBGAME, KXNHLGAME,
        KXBTC15M/KXBTC/KXBTCD/KXETH/KXETHD/KXSOL/KXXRP/KXDOGE, KXINX/KXNASDAQ100/KXFED/KXCPI).
      - Fetches Polymarket US /v1/events?active=true&closed=false (plus top active
        /v1/markets) and buckets client-side by category (since PM US ignores ?category=).
      - Matches strictly within the same category and deduplicates by ticker/slug.
    """
    cache_key = (category, limit_per_series, pm_event_limit, round(float(stake_usd), 2), round(float(min_net_roi_pct), 2), max_game_searches, max_book_checks, include_spreads_totals)
    now_ts = time.monotonic()
    cached_entry = _ARBS_CACHE.get(cache_key)
    if cached_entry and (now_ts - cached_entry[0]) < _ARBS_CACHE_TTL_SECONDS:
        hit = dict(cached_entry[1])
        hit["cached"] = True
        hit["cache_age_seconds"] = round(now_ts - cached_entry[0], 2)
        return hit

    target_cats = ["sports", "crypto", "finance"] if category == "all" else [category]
    pm_by_cat: dict[str, dict[str, dict[str, Any]]] = {c: {} for c in target_cats}
    ka_by_cat: dict[str, dict[str, dict[str, Any]]] = {c: {} for c in target_cats}
    errors: dict[str, str] = {}

    client = _get_upgrades_client()
    if True:
        # 1) Polymarket US: fetch open events (with nested markets) + high-volume open markets
        pm_ev_task = client.get(
            f"{POLYMARKET_US_BASE}/events",
            params={"active": "true", "closed": "false", "limit": pm_event_limit},
        )
        pm_mk_task = client.get(
            f"{POLYMARKET_US_BASE}/markets",
            params={"active": "true", "closed": "false", "orderBy": "volume", "limit": 200},
        )

        # 2) Kalshi v2: throttled fetch (Semaphore(2) + 0.18s spacing + 429 retry/backoff)
        ka_sem = asyncio.Semaphore(4)
        ka_series_meta = [(cat, st) for cat in target_cats for st in KALSHI_SERIES_BY_CATEGORY[cat]]

        async def _fetch_ka_series(st: str) -> Any:
            params = {
                "status": "open",
                "with_nested_markets": "true",
                "series_ticker": st,
                "limit": limit_per_series,
            }
            url = f"{KALSHI_PROD_READ_BASE}/events"
            async with ka_sem:
                return await _kalshi_get_paced(client, url, params=params, max_retries=2)

        all_res = await asyncio.gather(
            pm_ev_task,
            pm_mk_task,
            *[_fetch_ka_series(st) for _, st in ka_series_meta],
            return_exceptions=True,
        )
        pm_ev_res, pm_mk_res = all_res[0], all_res[1]
        ka_results = all_res[2:]
        ka_series_jobs = [(cat, st, None) for cat, st in ka_series_meta]

        # Parse Polymarket US events (with nested markets)
        if isinstance(pm_ev_res, Exception):
            errors["polymarket_us_events"] = str(pm_ev_res)
        elif pm_ev_res.status_code == 200:
            for ev in (pm_ev_res.json().get("events") or []):
                ev_cat = str(ev.get("category") or "")
                ev_title = str(ev.get("title") or "")
                ev_slug = str(ev.get("slug") or "")
                bucket = _classify_pm_category(ev_cat, ev_slug, ev_title)
                if not bucket or bucket not in pm_by_cat:
                    continue
                for m in (ev.get("markets") or []):
                    if m.get("closed") is True or m.get("active") is False:
                        continue
                    slug = str(m.get("slug") or m.get("id") or "")
                    title = str(m.get("question") or m.get("title") or ev_title or "")
                    if not slug or not title or is_blocked_combo(slug, title):
                        continue
                    pm_by_cat[bucket][slug] = {
                        "slug": slug,
                        "event_slug": ev_slug,
                        "title": title,
                        "category": bucket,
                        "tokens": _tokenize_title(f"{ev_title} {title}"),
                    }
        else:
            errors["polymarket_us_events"] = f"HTTP {pm_ev_res.status_code}"

        # Parse Polymarket US top-volume open markets (adds live game slates not in first 200 events)
        if isinstance(pm_mk_res, Exception):
            errors["polymarket_us_markets"] = str(pm_mk_res)
        elif pm_mk_res.status_code == 200:
            raw = pm_mk_res.json()
            items = raw.get("markets") if isinstance(raw, dict) else raw
            for m in (items or []):
                if m.get("closed") is True or m.get("active") is False:
                    continue
                slug = str(m.get("slug") or m.get("id") or "")
                title = str(m.get("question") or m.get("title") or "")
                if not slug or not title or is_blocked_combo(slug, title):
                    continue
                bucket = _classify_pm_category(str(m.get("category") or ""), slug, title)
                if not bucket or bucket not in pm_by_cat:
                    continue
                pm_by_cat[bucket].setdefault(
                    slug,
                    {
                        "slug": slug,
                        "title": title,
                        "category": bucket,
                        "tokens": _tokenize_title(title),
                    },
                )
        else:
            errors["polymarket_us_markets"] = f"HTTP {pm_mk_res.status_code}"

        # Parse Kalshi v2 series event results (deduplicated by ticker)
        for (cat, st, _), res in zip(ka_series_jobs, ka_results):
            if isinstance(res, Exception):
                errors[f"kalshi_{st}"] = str(res)
                continue
            if res.status_code != 200:
                errors[f"kalshi_{st}"] = f"HTTP {res.status_code}"
                continue
            evs = res.json().get("events") or []
            for ev in evs:
                ev_title = str(ev.get("title") or "")
                for m in (ev.get("markets") or []):
                    m_status = str(m.get("status") or "").lower()
                    if m_status and m_status not in {"open", "active"}:
                        continue
                    ticker = str(m.get("ticker") or "")
                    title = str(m.get("title") or ev_title or "")
                    if not ticker or not title or is_blocked_combo(ticker, title):
                        continue
                    ka_by_cat[cat][ticker] = {
                        "ticker": ticker,
                        "series_ticker": st,
                        "event_ticker": str(ev.get("event_ticker") or ""),
                        "title": title,
                        "event_title": ev_title,
                        "yes_sub_title": str(m.get("yes_sub_title") or ""),
                        "category": cat,
                        "tokens": _tokenize_title(f"{ev_title} {title}"),
                    }

        # Match strictly within each category
        candidates: list[tuple[float, str, dict[str, Any], dict[str, Any]]] = []
        matched_by_cat: dict[str, int] = {c: 0 for c in target_cats}

        # A) Deterministic Polymarket US /v1/search lookup for live Kalshi single-game sports events
        if "sports" in target_cats and ka_by_cat.get("sports"):
            ka_games: dict[str, dict[str, Any]] = {}
            for ka in ka_by_cat["sports"].values():
                ev_tk = ka.get("event_ticker") or ""
                if not ev_tk or ev_tk in ka_games:
                    continue
                meta = _parse_kalshi_game_event(ev_tk, ka.get("event_title") or "")
                if meta:
                    ka_games[ev_tk] = {"meta": meta, "markets": []}
            for ka in ka_by_cat["sports"].values():
                ev_tk = ka.get("event_ticker") or ""
                if ev_tk in ka_games:
                    ka_games[ev_tk]["markets"].append(ka)

            # Query soonest events first (bounded to keep Azure fast & $0-friendly)
            ordered_games = sorted(ka_games.values(), key=lambda g: g["meta"]["date_iso"])[:max_game_searches]
            pm_sem = asyncio.Semaphore(6)

            async def _pm_search_game(game: dict[str, Any]) -> tuple[dict[str, Any], Any]:
                async with pm_sem:
                    await asyncio.sleep(0.02)
                    try:
                        r = await client.get(
                            f"{POLYMARKET_US_BASE}/search",
                            params={"query": game["meta"]["query"]},
                        )
                        return game, r
                    except Exception as exc:
                        return game, exc

            search_results = await asyncio.gather(*[_pm_search_game(g) for g in ordered_games])
            for game, sres in search_results:
                meta = game["meta"]
                if isinstance(sres, Exception) or sres.status_code != 200:
                    continue
                for ev in (sres.json().get("events") or []):
                    ev_slug = str(ev.get("slug") or "")
                    ev_title = str(ev.get("title") or "")
                    if not _slug_matches_kalshi_game(ev_slug, ev_title, meta):
                        continue
                    ev_markets = [m for m in (ev.get("markets") or []) if m.get("closed") is not True and m.get("active") is not False]
                    pm_is_3way = _is_three_way_soccer_event(ev_markets)
                    ka_is_3way = _is_three_way_soccer_event(game["markets"])
                    # Hard guard: NEVER cross-match a 3-way (Win/Draw/Win) event against a 2-way market!
                    if pm_is_3way != ka_is_3way:
                        continue

                    # Soccer 3-way exact same-team binary leg match (`atc-...-{team}` <-> `KX...-{TEAM}`)
                    if pm_is_3way and ka_is_3way:
                        for pm_m in ev_markets:
                            mslug = str(pm_m.get("slug") or "").lower()
                            mtitle = str(pm_m.get("question") or pm_m.get("title") or ev_title)
                            if not mslug.startswith("atc-") or is_blocked_combo(mslug, mtitle):
                                continue
                            pm_suffix = mslug.rsplit("-", 1)[-1]
                            if pm_suffix in {"draw", "tie"}:
                                continue
                            for km in game["markets"]:
                                ka_suffix = km["ticker"].rsplit("-", 1)[-1].lower()
                                ka_sub = (km.get("yes_sub_title") or km.get("title") or "").lower()
                                if ka_suffix in {"draw", "tie"}:
                                    continue
                                if (ka_suffix.startswith(pm_suffix[:3]) or pm_suffix.startswith(ka_suffix[:3])) or (pm_suffix in ka_sub):
                                    pm_rec = {
                                        "slug": mslug,
                                        "event_slug": ev_slug,
                                        "title": mtitle,
                                        "event_title": ev_title,
                                        "category": "sports",
                                        "market_kind": "soccer_3way_leg",
                                        "tokens": _tokenize_title(f"{ev_title} {mtitle}"),
                                    }
                                    pm_by_cat["sports"][mslug] = pm_rec
                                    candidates.append((1.0, "sports", pm_rec, km))
                                    matched_by_cat["sports"] += 1
                                    break
                        break

                    # Pick exact 2-way moneyline market (`aec-{league}-...`, no spreads/totals/combos)
                    ml_market = None
                    for m in ev_markets:
                        mslug = str(m.get("slug") or "")
                        mtitle = str(m.get("question") or m.get("title") or ev_title)
                        if not mslug.startswith("aec-") or is_blocked_combo(mslug, mtitle):
                            continue
                        ml_market = {
                            "slug": mslug,
                            "event_slug": ev_slug,
                            "title": mtitle,
                            "event_title": ev_title,
                            "category": "sports",
                            "market_kind": "moneyline_2way",
                            "tokens": _tokenize_title(f"{ev_title} {mtitle}"),
                        }
                        break
                    if not ml_market:
                        continue
                    pm_by_cat["sports"][ml_market["slug"]] = ml_market

                    # Exact-line Spreads & Totals matching when both venues expose the same line
                    if include_spreads_totals:
                        for m in ev_markets:
                            mslug = str(m.get("slug") or "")
                            mtitle = str(m.get("question") or m.get("title") or "")
                            if is_blocked_combo(mslug, mtitle):
                                continue
                            pm_spec = _parse_pm_spread_total(mslug, mtitle)
                            if not pm_spec:
                                continue
                            for km in game["markets"]:
                                ka_spec = _parse_kalshi_spread_total(
                                    km["ticker"], km.get("yes_sub_title") or "", km.get("title") or ""
                                )
                                if _lines_match_strict(pm_spec, ka_spec):
                                    pm_st_rec = {
                                        "slug": mslug,
                                        "event_slug": ev_slug,
                                        "title": mtitle,
                                        "event_title": ev_title,
                                        "category": "sports",
                                        "market_kind": pm_spec["kind"],
                                        "line": pm_spec["line"],
                                        "tokens": _tokenize_title(f"{ev_title} {mtitle}"),
                                    }
                                    pm_by_cat["sports"][mslug] = pm_st_rec
                                    candidates.append((1.0, "sports", pm_st_rec, km))
                                    matched_by_cat["sports"] += 1
                                    break
                    # Orient sides strictly by matching Kalshi YES team to PM's FIRST team (PM YES = Team A)
                    # Protects against flipped away/home ordering (e.g. PM prov-syra vs Kalshi SYRPROV).
                    pm_slug_parts = ml_market["slug"].lower().split("-")
                    # Typical PM slug: aec-{league}-{team1}-{team2}-YYYY-MM-DD
                    pm_team1_code = pm_slug_parts[2] if len(pm_slug_parts) >= 4 else ""
                    pm_team1_name = ""
                    vs_parts = re.split(r"\s+(?:vs\.?|at|@)\s+", ev_title.strip(), maxsplit=1, flags=re.IGNORECASE)
                    if vs_parts:
                        pm_team1_name = vs_parts[0].strip().lower()
                    pm_t1_words = [w for w in re.findall(r"[a-z]+", pm_team1_name) if len(w) >= 3]

                    ka_team_a = None
                    for km in game["markets"]:
                        suffix = km["ticker"].rsplit("-", 1)[-1].lower()
                        sub = (km.get("yes_sub_title") or km.get("title") or "").lower()
                        code_match = bool(
                            len(pm_team1_code) >= 3
                            and len(suffix) >= 3
                            and (suffix.startswith(pm_team1_code[:3]) or pm_team1_code.startswith(suffix[:3]))
                        )
                        word_match = any(w in sub for w in pm_t1_words)
                        if code_match or word_match:
                            ka_team_a = km
                            break
                    if not ka_team_a:
                        continue
                    candidates.append((1.0, "sports", ml_market, ka_team_a))
                    matched_by_cat["sports"] += 1
                    break

        # B) Same-category strict token matcher for crypto, finance, and any remaining sports
        for cat in target_cats:
            if cat == "sports" and matched_by_cat["sports"] > 0:
                continue
            pm_list = list(pm_by_cat[cat].values())
            ka_list = list(ka_by_cat[cat].values())
            cat_cands: list[tuple[float, str, dict[str, Any], dict[str, Any]]] = []
            for pm in pm_list:
                pm_league = _detect_sports_league(pm["slug"], pm["title"]) if cat == "sports" else None
                pm_fut = _is_futures_market(pm["slug"], pm["title"]) if cat == "sports" else False
                for ka in ka_list:
                    if cat == "sports":
                        ka_league = _detect_sports_league(ka["ticker"], ka["title"])
                        ka_fut = _is_futures_market(ka["ticker"], ka["title"])
                        if pm_league and ka_league and pm_league != ka_league:
                            continue
                        if pm_fut != ka_fut:
                            continue
                    score = _jaccard(pm["tokens"], ka["tokens"])
                    if score >= min_match_score:
                        cat_cands.append((score, cat, pm, ka))
            cat_cands.sort(key=lambda x: x[0], reverse=True)
            matched_by_cat[cat] = len(cat_cands)
            candidates.extend(cat_cands[:max_book_checks])

        candidates.sort(key=lambda x: x[0], reverse=True)
        top_pairs = candidates[:max_book_checks]

        # Walk both order books for top matched pairs concurrently (capped at 4 pairs in flight)
        opportunities: list[dict[str, Any]] = []
        _bk_sem = asyncio.Semaphore(4)

        async def _fetch_pair_books(pair: tuple[float, str, dict[str, Any], dict[str, Any]]):
            _score, _cat, _pm, _ka = pair
            async with _bk_sem:
                try:
                    pb, kb = await asyncio.gather(
                        fetch_polymarket_us_book(client, _pm["slug"]),
                        fetch_kalshi_book(client, _ka["ticker"]),
                    )
                    return pair, pb, kb, None
                except Exception as exc:
                    return pair, None, None, exc

        pair_book_results = await asyncio.gather(*[_fetch_pair_books(p) for p in top_pairs])
        for (score, cat, pm, ka), pm_book, ka_book, bk_err in pair_book_results:
            if bk_err is not None or pm_book is None or ka_book is None:
                errors[f"{pm['slug']}|{ka['ticker']}"] = str(bk_err)
                continue

            for pm_side, ka_side in (("yes", "no"), ("no", "yes")):
                pm_asks, pm_bid = parse_polymarket_us_asks(pm_book, pm_side)
                ka_asks, ka_bid = parse_kalshi_asks(ka_book, ka_side)
                pm_stats = walk_ask_book(pm_asks, "polymarket_us", stake_usd, "taker", pm_bid)
                ka_stats = walk_ask_book(ka_asks, "kalshi", stake_usd, "taker", ka_bid)

                if pm_stats["vwap_price"] is None or ka_stats["vwap_price"] is None:
                    continue

                matched_c = min(pm_stats["filled_contracts"], ka_stats["filled_contracts"])
                if matched_c <= 0:
                    continue

                pm_fee = polymarket_us_fee_usd(matched_c, pm_stats["vwap_price"], "taker")
                ka_fee = kalshi_taker_fee_usd(matched_c, ka_stats["vwap_price"])
                total_cost = matched_c * (pm_stats["vwap_price"] + ka_stats["vwap_price"]) + pm_fee + ka_fee
                net_profit = matched_c - total_cost
                net_roi_pct = round((net_profit / total_cost) * 100.0, 2) if total_cost > 0 else -100.0

                if net_roi_pct < min_net_roi_pct:
                    continue

                pm_liq, pm_risk = _stability_and_risk_score(pm_stats, stake_usd)
                ka_liq, ka_risk = _stability_and_risk_score(ka_stats, stake_usd)
                combined_liq = round(min(pm_liq, ka_liq), 1)
                combined_risk = max(pm_risk, ka_risk)

                bet_first = (
                    "polymarket_us"
                    if (pm_risk, -pm_stats["total_book_depth_usd"])
                    >= (ka_risk, -ka_stats["total_book_depth_usd"])
                    else "kalshi"
                )

                hold_pct = round(-net_roi_pct, 2)
                pm_sp = pm_stats.get("spread_cents")
                ka_sp = ka_stats.get("spread_cents")
                max_width = max([v for v in (pm_sp, ka_sp) if v is not None], default=None)
                p_score, p_tier = compute_priority_score(
                    kind="game",
                    net_roi_pct=net_roi_pct,
                    market_width_cents=max_width,
                    liquidity_score=combined_liq,
                    fill_risk_score=combined_risk,
                )
                _k_yes = (ka.get("yes_sub_title") or ka.get("title") or "").replace(" wins", "").strip()
                _k_parts = re.split(r"\s+(?:vs\.?|at|@)\s+", (ka.get("event_title") or "").strip(), maxsplit=1, flags=re.IGNORECASE)
                _k_no = next((p.strip() for p in _k_parts if p.strip().lower() not in _k_yes.lower() and _k_yes.lower() not in p.strip().lower()), None) if len(_k_parts) == 2 else None
                _pm_parts = re.split(r"\s+(?:vs\.?|at|@)\s+", (pm.get("event_title") or "").strip(), maxsplit=1, flags=re.IGNORECASE)
                _pm_yes = _pm_parts[0].strip() if len(_pm_parts) == 2 else None
                _pm_no = _pm_parts[1].strip() if len(_pm_parts) == 2 else None
                guard = classify_opportunity(
                    category=cat,
                    market_kind=pm.get("market_kind") or "moneyline_2way",
                    net_roi_pct=net_roi_pct,
                    kalshi_yes_team=_k_yes,
                    kalshi_no_team=_k_no,
                    kalshi_side=ka_side,
                    kalshi_bid=ka_stats.get("best_bid"),
                    kalshi_ask=ka_stats.get("best_ask"),
                    pm_yes_team=_pm_yes,
                    pm_no_team=_pm_no,
                    pm_side=pm_side,
                    pm_bid=pm_stats.get("best_bid"),
                    pm_ask=pm_stats.get("best_ask"),
                    line_kalshi=pm.get("line"),
                    line_pm=pm.get("line"),
                    matched_contracts=matched_c,
                )
                if guard.classification == "ANOMALY_QUARANTINED":
                    p_tier = "ANOMALY_QUARANTINED"
                    p_score = 0
                vol_meta = classify_volume_tier(matched_c, max_width)
                opportunities.append({
                    "classification": guard.classification,
                    "guaranteed_profit": guard.guaranteed_profit,
                    "guard_reasons": guard.reasons,
                    "volume_tier": vol_meta["volume_tier"],
                    "execution_note": vol_meta["execution_note"],
                    "priority_score": p_score,
                    "priority_tier": p_tier,
                    "hold_pct": hold_pct,
                    "market_width_cents": max_width,
                    "category": cat,
                    "market_kind": pm.get("market_kind") or "moneyline_2way",
                    "line": pm.get("line"),
                    "match_score": round(score, 3),
                    "event_title": pm["title"],
                    "kalshi_title": ka["title"],
                    "polymarket_slug": pm["slug"],
                    "polymarket_event_slug": str(pm.get("event_slug") or "").strip() or None,
                    "poly_url": (
                        f"https://polymarket.us/event/{urllib.parse.quote(str(pm.get('event_slug')).strip(), safe='')}"
                        if str(pm.get("event_slug") or "").strip()
                        else "https://polymarket.us/sports"
                    ),
                    "polymarket_side": pm_side,
                    "kalshi_ticker": ka["ticker"],
                    "kalshi_side": ka_side,
                    "matched_contracts": round(matched_c, 2),
                    "max_fillable_stake_usd": round(total_cost, 2),
                    "total_fees_usd": round(pm_fee + ka_fee, 4),
                    "net_profit_usd": round(net_profit, 2),
                    "net_roi_pct": net_roi_pct,
                    "liquidity_score": combined_liq,
                    "fill_risk_score": combined_risk,
                    "bet_first": bet_first,
                    "combined_cost_usd": round(total_cost, 2),
                    "legs": {
                        "polymarket_us": {
                            **pm_stats,
                            "market": pm["slug"],
                            "slug": pm["slug"],
                            "side": pm_side,
                            "price": round(pm_stats["vwap_price"], 4),
                            "ask_cents": round(pm_stats["vwap_price"] * 100.0, 2),
                            "fee_usd": round(pm_fee, 4),
                            "liquidity_score": pm_liq,
                            "fill_risk_score": pm_risk,
                        },
                        "kalshi": {
                            **ka_stats,
                            "market": ka["ticker"],
                            "ticker": ka["ticker"],
                            "side": ka_side,
                            "price": round(ka_stats["vwap_price"], 4),
                            "ask_cents": round(ka_stats["vwap_price"] * 100.0, 2),
                            "fee_usd": round(ka_fee, 4),
                            "liquidity_score": ka_liq,
                            "fill_risk_score": ka_risk,
                        },
                    },
                })

    opportunities.sort(key=lambda x: (x["priority_score"], x["net_roi_pct"]), reverse=True)
    scanned_by_category = {
        cat: {
            "polymarket_us": len(pm_by_cat[cat]),
            "kalshi": len(ka_by_cat[cat]),
            "matched_pairs": matched_by_cat[cat],
        }
        for cat in target_cats
    }
    rebate_active, rebate_note = get_pm_us_rebate_status()
    payload = {
        "execution_mode": EXECUTION_MODE,
        "kalshi_use_demo": KALSHI_USE_DEMO,
        "pm_us_rebate_active": rebate_active,
        "pm_us_rebate_multiplier": round(1.0 - PM_US_REBATE_FRACTION, 2) if rebate_active else 1.0,
        "pm_us_rebate_note": rebate_note,
        "category": category,
        "compliance": "US single-market only (Polymarket US + Kalshi v2; no parlays/combos)",
        "cached": False,
        "cache_age_seconds": 0.0,
        "scanned": {
            "polymarket_us": sum(len(v) for v in pm_by_cat.values()),
            "kalshi": sum(len(v) for v in ka_by_cat.values()),
            "matched_pairs": sum(matched_by_cat.values()),
        },
        "scanned_by_category": scanned_by_category,
        "category_notes": {
            "sports": "Deterministic match across NBA, NFL, CBB, CFB, NHL, Soccer (3-way guarded), Tennis, plus exact-line spreads/totals.",
            "crypto": (
                "Actively scanned on both venues. Structural mismatch when 0 pairs match: "
                "Kalshi lists short-term 15m/hourly/daily price buckets (KXBTC15M, KXBTC, KXETH), "
                "while Polymarket US lists annual milestone/legislation contracts."
            ),
            "finance": (
                "Actively scanned on both venues. Structural mismatch when 0 pairs match: "
                "Kalshi lists next-session S&P/Nasdaq ranges and 2027 FOMC strikes, "
                "while Polymarket US lists 2026 IPOs, CEO/Fed departures, and annual rate-cut questions."
            ),
        },
        "arbs": opportunities,
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _ARBS_CACHE[cache_key] = (time.monotonic(), payload)
    return payload


# ---------------------------------------------------------------------------
# UPGRADE 3: Sharp Fair-Value Anchor & ESPN Injury Kill-Switch
# ---------------------------------------------------------------------------

def american_to_implied(odds: float) -> float:
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return abs(odds) / (abs(odds) + 100.0)


def devig_multiplicative(probs: list[float]) -> list[float]:
    total = sum(probs)
    if total <= 0:
        return probs
    return [round(p / total, 6) for p in probs]


def devig_power(probs: list[float], tol: float = 1e-7, max_iter: int = 100) -> list[float]:
    """
    Power devig solves sum(p_i^k) = 1.0 using binary search.
    Penalizes longshots slightly more realistically than multiplicative devig.
    """
    if not probs or any(p <= 0 or p >= 1 for p in probs):
        return devig_multiplicative(probs)
    total = sum(probs)
    if abs(total - 1.0) < 1e-6:
        return [round(p, 6) for p in probs]

    lo, hi = 0.2, 5.0
    for _ in range(max_iter):
        mid = (lo + hi) / 2.0
        s = sum(p ** mid for p in probs)
        if abs(s - 1.0) < tol:
            lo = hi = mid
            break
        if s > 1.0:
            lo = mid
        else:
            hi = mid
    k = (lo + hi) / 2.0
    return [round(p ** k, 6) for p in probs]


class BookQuote(BaseModel):
    book: str = Field(..., examples=["pinnacle", "draftkings", "fanduel"])
    odds_a: float = Field(..., description="American odds for side A (e.g. -145)")
    odds_b: float = Field(..., description="American odds for side B (e.g. +122)")
    weight: float = Field(default=1.0, gt=0)


class FairValueRequest(BaseModel):
    market_price: Optional[float] = Field(default=None, gt=0, lt=1, description="Current Kalshi/PM ask price (0..1)")
    venue: Literal["kalshi", "polymarket_us"] = "kalshi"
    liquidity: Literal["taker", "maker"] = "taker"
    method: Literal["power", "multiplicative"] = "power"
    quotes: list[BookQuote] = Field(default_factory=list)
    odds_api_sport: Optional[str] = Field(default=None, description="Optional Odds API sport key if ODDS_API_KEY env is set")
    event_query: Optional[str] = Field(default=None, description="Optional team/player substring to match from Odds API")


DEFAULT_SHARP_WEIGHTS = {"pinnacle": 3.0, "circa": 2.5, "fanduel": 1.2, "draftkings": 1.0}


async def _fetch_odds_api_quotes(sport_key: str, event_query: Optional[str]) -> list[BookQuote]:
    api_key = os.getenv("ODDS_API_KEY", "").strip()
    if not api_key:
        return []
    url = f"{ODDS_API_BASE}/sports/{sport_key}/odds"
    params = {
        "apiKey": api_key,
        "regions": "us,eu",
        "markets": "h2h",
        "oddsFormat": "american",
        "bookmakers": "pinnacle,draftkings,fanduel",
    }
    client = _get_upgrades_client()
    if True:
        resp = await client.get(url, params=params)
        if resp.status_code != 200:
            return []
        events = resp.json()

    target = None
    q = (event_query or "").lower()
    for ev in events:
        haystack = f"{ev.get('home_team', '')} {ev.get('away_team', '')}".lower()
        if not q or q in haystack:
            target = ev
            break
    if not target:
        return []

    quotes: list[BookQuote] = []
    for bm in target.get("bookmakers", []):
        key = bm.get("key", "").lower()
        h2h = next((m for m in bm.get("markets", []) if m.get("key") == "h2h"), None)
        if not h2h or len(h2h.get("outcomes", [])) < 2:
            continue
        o1, o2 = h2h["outcomes"][0]["price"], h2h["outcomes"][1]["price"]
        quotes.append(BookQuote(book=key, odds_a=float(o1), odds_b=float(o2), weight=DEFAULT_SHARP_WEIGHTS.get(key, 1.0)))
    return quotes


@router.post("/edge/fairvalue")
async def edge_fairvalue(req: FairValueRequest) -> dict[str, Any]:
    """
    Compute devigged sharp consensus fair value (Power or Multiplicative).
    Uses ODDS_API_KEY from env when supplied + odds_api_sport provided;
    gracefully falls back to DraftKings/FanDuel/Pinnacle quotes in request body.
    """
    source = "manual_quotes"
    quotes = list(req.quotes)

    # Prefer SharpAPI when any SHARP_API_KEY* env var is configured
    if req.odds_api_sport and _get_sharpapi_keys():
        sharp_res = await _fetch_sharpapi_odds(sport=req.odds_api_sport, market="moneyline", limit=50)
        if sharp_res.get("ok") and sharp_res.get("odds"):
            q_sub = (req.event_query or "").lower()
            for item in sharp_res["odds"]:
                hay = f"{item.get('home_team', '')} {item.get('away_team', '')} {item.get('event', '')}".lower()
                if q_sub and q_sub not in hay:
                    continue
                oa = item.get("odds_a") or item.get("home_odds")
                ob = item.get("odds_b") or item.get("away_odds")
                if oa is not None and ob is not None:
                    quotes.append(BookQuote(book=str(item.get("book") or "sharpapi"), odds_a=float(oa), odds_b=float(ob), weight=3.0))
                    source = "sharpapi_env"
                    break

    if not quotes and req.odds_api_sport and os.getenv("ODDS_API_KEY", "").strip():
        live_quotes = await _fetch_odds_api_quotes(req.odds_api_sport, req.event_query)
        if live_quotes:
            quotes = live_quotes
            source = "the_odds_api_env"

    if not quotes:
        raise HTTPException(
            status_code=400,
            detail="No sharp quotes available. Pass `quotes` (DraftKings/FanDuel/Pinnacle) or configure ODDS_API_KEY env var.",
        )

    devig_fn = devig_power if req.method == "power" else devig_multiplicative
    weighted_a = 0.0
    weighted_b = 0.0
    total_w = 0.0
    breakdown: list[dict[str, Any]] = []

    for q in quotes:
        imp_a = american_to_implied(q.odds_a)
        imp_b = american_to_implied(q.odds_b)
        fair_a, fair_b = devig_fn([imp_a, imp_b])
        w = q.weight * DEFAULT_SHARP_WEIGHTS.get(q.book.lower(), 1.0) if source == "manual_quotes" and q.weight == 1.0 else q.weight
        weighted_a += fair_a * w
        weighted_b += fair_b * w
        total_w += w
        breakdown.append({
            "book": q.book,
            "odds_a": q.odds_a,
            "odds_b": q.odds_b,
            "raw_hold_pct": round((imp_a + imp_b - 1.0) * 100.0, 2),
            "fair_a": round(fair_a, 4),
            "fair_b": round(fair_b, 4),
            "weight": round(w, 2),
        })

    consensus_a = round(weighted_a / total_w, 4)
    consensus_b = round(weighted_b / total_w, 4)

    edge_summary = None
    if req.market_price is not None:
        fee_per_contract = compute_fee_usd(req.venue, 1.0, req.market_price, req.liquidity)
        eff_cost = req.market_price + fee_per_contract
        ev_per_contract = consensus_a - eff_cost
        ev_roi_pct = (ev_per_contract / eff_cost) * 100.0 if eff_cost > 0 else 0.0
        edge_summary = {
            "venue": req.venue,
            "market_price": req.market_price,
            "fee_per_contract_usd": round(fee_per_contract, 4),
            "effective_cost": round(eff_cost, 4),
            "edge_cents": round((consensus_a - eff_cost) * 100.0, 2),
            "ev_roi_pct": round(ev_roi_pct, 2),
            "signal": "PLUS_EV" if ev_roi_pct >= 2.0 else ("FAIR" if ev_roi_pct >= -1.0 else "NEGATIVE_EV"),
        }

    return {
        "source": source,
        "odds_api_configured": bool(os.getenv("ODDS_API_KEY", "").strip()),
        "method": req.method,
        "fair_prob_a": consensus_a,
        "fair_prob_b": consensus_b,
        "books": breakdown,
        "edge": edge_summary,
        "timestamp": int(time.time()),
    }


@router.get("/espn/injuries/{sport}")
async def espn_injuries(
    sport: str,
    team: Optional[str] = Query(None, description="Optional team name/abbreviation filter"),
) -> dict[str, Any]:
    """
    Pull live ESPN injury & status flags for supported sports.
    Late scratches (Out / Doubtful / Suspended / Inactive) trigger a
    `KILL_SWITCH: DO NOT BUY DIP` flag.
    """
    sport_key = sport.lower().strip()
    path = ESPN_SPORT_PATHS.get(sport_key)
    if not path:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported sport '{sport}'. Use one of: {sorted(ESPN_SPORT_PATHS.keys())}",
        )

    url = f"{ESPN_BASE}/{path}/injuries"
    client = _get_upgrades_client()
    if True:
        resp = await client.get(url)
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"ESPN injuries endpoint returned HTTP {resp.status_code}")
        data = resp.json()

    team_filter = (team or "").strip().lower()
    entries: list[dict[str, Any]] = []
    kill_switches: list[dict[str, Any]] = []

    for team_block in (data.get("injuries") or []):
        team_name = str(team_block.get("displayName") or team_block.get("team", {}).get("displayName") or "")
        if team_filter and team_filter not in team_name.lower():
            continue
        for inj in (team_block.get("injuries") or []):
            athlete = inj.get("athlete") or {}
            player_name = str(athlete.get("displayName") or athlete.get("shortName") or "Unknown")
            position = str((athlete.get("position") or {}).get("abbreviation") or "")
            status = str(inj.get("status") or "").strip()
            status_l = status.lower()
            detail = str(inj.get("shortComment") or inj.get("longComment") or "")

            flag = "OK"
            if any(k in status_l for k in INJURY_KILL_STATUSES):
                flag = "KILL_SWITCH: DO NOT BUY DIP"
            elif any(k in status_l for k in INJURY_WARN_STATUSES):
                flag = "CAUTION: MONITOR PRE-TIP"

            rec = {
                "team": team_name,
                "player": player_name,
                "position": position,
                "status": status,
                "flag": flag,
                "detail": detail[:220],
                "date": inj.get("date"),
            }
            entries.append(rec)
            if flag.startswith("KILL_SWITCH"):
                kill_switches.append(rec)

    return {
        "sport": sport_key,
        "team_filter": team or None,
        "total_injuries": len(entries),
        "kill_switch_count": len(kill_switches),
        "overall_flag": "KILL_SWITCH: DO NOT BUY DIP" if kill_switches else "CLEAR",
        "kill_switches": kill_switches[:25],
        "injuries": entries[:120],
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# UPGRADE 4: Smart Alert Rule Evaluator (/alerts/check)
# ---------------------------------------------------------------------------

class AlertRules(BaseModel):
    min_net_roi_pct: float = Field(default=1.5, description="Minimum net ROI % after fees")
    min_depth_usd: float = Field(default=100.0, ge=0, description="Minimum fillable depth USD")
    min_dip_cents: float = Field(default=5.0, ge=0, description="Minimum dip size in cents")
    max_fill_risk: int = Field(default=7, ge=1, le=10)
    block_on_kill_switch: bool = True


class AlertCandidate(BaseModel):
    label: str
    kind: Literal["arb", "dip", "fairvalue"] = "arb"
    net_roi_pct: Optional[float] = None
    depth_usd: Optional[float] = None
    dip_cents: Optional[float] = None
    fill_risk_score: Optional[int] = None
    injury_flag: Optional[str] = None
    bet_first: Optional[str] = None
    url: Optional[str] = None


class AlertCheckRequest(BaseModel):
    rules: AlertRules = Field(default_factory=AlertRules)
    candidates: list[AlertCandidate] = Field(default_factory=list)
    dispatch_webhook: bool = Field(
        default=False,
        description="If true and ALERT_WEBHOOK_URL env var is set, POST triggered alerts.",
    )


async def _send_alert_webhook(webhook_url: str, triggered: list[dict[str, Any]]) -> dict[str, Any]:
    lines = [f"FlatLine Pro Alert ({len(triggered)} hit{'s' if len(triggered) != 1 else ''}):"]
    for t in triggered[:10]:
        lines.append(
            f"- [{t['kind'].upper()}] {t['label']} | ROI={t.get('net_roi_pct')}% | "
            f"Depth=${t.get('depth_usd')} | Dip={t.get('dip_cents')}c | BetFirst={t.get('bet_first') or 'n/a'}"
        )
    summary_text = "\n".join(lines)

    # Auto-shape payload for Discord vs ntfy/generic JSON webhook
    if "discord.com/api/webhooks" in webhook_url:
        payload: Any = {"content": summary_text[:1950]}
    else:
        payload = {"title": "FlatLine Pro Alert", "message": summary_text, "alerts": triggered[:10]}

    client = _get_upgrades_client()
    if True:
        resp = await client.post(webhook_url, json=payload)
        return {"sent": resp.status_code < 300, "status_code": resp.status_code}


@router.post("/alerts/check")
async def alerts_check(req: AlertCheckRequest) -> dict[str, Any]:
    """
    Evaluate configurable alert rules across arb/dip/fair-value candidates and
    optionally POST triggered alerts to ALERT_WEBHOOK_URL (env var only).
    """
    triggered: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for c in req.candidates:
        reasons: list[str] = []
        if req.rules.block_on_kill_switch and c.injury_flag and "KILL_SWITCH" in c.injury_flag.upper():
            reasons.append("blocked_by_injury_kill_switch")
        if c.depth_usd is not None and c.depth_usd < req.rules.min_depth_usd:
            reasons.append(f"depth_below_{req.rules.min_depth_usd}")
        if c.fill_risk_score is not None and c.fill_risk_score > req.rules.max_fill_risk:
            reasons.append(f"fill_risk_above_{req.rules.max_fill_risk}")

        if c.kind == "dip":
            if c.dip_cents is None or c.dip_cents < req.rules.min_dip_cents:
                reasons.append(f"dip_below_{req.rules.min_dip_cents}c")
        else:
            if c.net_roi_pct is None or c.net_roi_pct < req.rules.min_net_roi_pct:
                reasons.append(f"roi_below_{req.rules.min_net_roi_pct}pct")

        record = c.model_dump()
        if reasons:
            record["reject_reasons"] = reasons
            rejected.append(record)
        else:
            triggered.append(record)

    webhook_status = {"configured": False, "sent": False}
    webhook_url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if webhook_url:
        webhook_status["configured"] = True
        if req.dispatch_webhook and triggered:
            try:
                webhook_status.update(await _send_alert_webhook(webhook_url, triggered))
            except Exception as exc:
                webhook_status["error"] = str(exc)

    return {
        "rules": req.rules.model_dump(),
        "triggered_count": len(triggered),
        "rejected_count": len(rejected),
        "triggered": triggered,
        "rejected": rejected,
        "webhook": webhook_status,
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# UPGRADE 5: GET /catalysts — AI, Stocks, Crypto & Macro News Impact Tagger
# ---------------------------------------------------------------------------

FLATLINE_STOCKS = ["VOO", "QQQM", "MSFT", "NVDA", "GOOGL", "AMZN", "BRK.B", "AVGO", "COST", "LLY"]
RELATED_AI_TICKERS = ["AMD", "ORCL", "ANT"]
FLATLINE_CRYPTO = ["BTC", "ETH", "SOL", "XRP", "DOGE", "SUI", "AVAX", "LINK", "ADA"]

_STOCK_PATTERNS: dict[str, re.Pattern[str]] = {
    "VOO": re.compile(r"\b(voo|s&p\s*500|sp500|vanguard s&p)\b", re.I),
    "QQQM": re.compile(r"\b(qqqm|qqq|nasdaq[-\s]*100)\b", re.I),
    "MSFT": re.compile(r"\b(msft|microsoft|azure|openai)\b", re.I),
    "NVDA": re.compile(r"\b(nvda|nvidia|blackwell|cuda|gpu)\b", re.I),
    "GOOGL": re.compile(r"\b(googl|google|alphabet|gemini|deepmind)\b", re.I),
    "AMZN": re.compile(r"\b(amzn|amazon|aws|trainium)\b", re.I),
    "BRK.B": re.compile(r"\b(brk\.?b|berkshire|buffett)\b", re.I),
    "AVGO": re.compile(r"\b(avgo|broadcom)\b", re.I),
    "COST": re.compile(r"\b(cost|costco)\b", re.I),
    "LLY": re.compile(r"\b(lly|eli lilly|zepbound|mounjaro)\b", re.I),
    "AMD": re.compile(r"\b(amd|advanced micro devices|mi300|mi350)\b", re.I),
    "ORCL": re.compile(r"\b(orcl|oracle)\b", re.I),
    "ANT": re.compile(r"\b(anthropic|claude)\b", re.I),
}

_CRYPTO_PATTERNS: dict[str, re.Pattern[str]] = {
    "BTC": re.compile(r"\b(btc|bitcoin)\b", re.I),
    "ETH": re.compile(r"\b(eth|ethereum)\b", re.I),
    "SOL": re.compile(r"\b(sol|solana)\b", re.I),
    "XRP": re.compile(r"\b(xrp|ripple)\b", re.I),
    "DOGE": re.compile(r"\b(doge|dogecoin)\b", re.I),
    "SUI": re.compile(r"\b(sui|mysten)\b", re.I),
    "AVAX": re.compile(r"\b(avax|avalanche)\b", re.I),
    "LINK": re.compile(r"\b(link|chainlink)\b", re.I),
    "ADA": re.compile(r"\b(ada|cardano)\b", re.I),
}

_AI_INFRA_PATTERN = re.compile(
    r"\b(nvidia|anthropic|claude|openai|ai deal|data center|ai infrastructure|compute|gpu|semiconductor|amd|broadcom|microsoft|azure|aws|hyperscaler)\b",
    re.I,
)
_MACRO_PATTERN = re.compile(
    r"\b(fed|fomc|powell|interest rate|rate cut|rate hike|inflation|cpi|pce|jobs report|payroll|tariff|treasury|yield|gdp|recession)\b",
    re.I,
)

# Speculative narrative beta tokens (EXPLICITLY indirect correlation / sentiment links — NOT direct partnerships)
_AI_NARRATIVE_BETA = [
    {"symbol": "RENDER", "theme": "AI GPU compute narrative", "relationship": "indirect_sentiment_beta"},
    {"symbol": "NEAR", "theme": "AI agent / compute narrative", "relationship": "indirect_sentiment_beta"},
    {"symbol": "FIL", "theme": "Decentralized AI data storage", "relationship": "indirect_sentiment_beta"},
    {"symbol": "ICP", "theme": "On-chain AI compute narrative", "relationship": "indirect_sentiment_beta"},
]

_CATALYST_FEEDS = [
    ("ai_semis", "https://news.google.com/rss/search?q=NVIDIA+OR+Anthropic+OR+Microsoft+OR+AMD+AI+infrastructure&hl=en-US&gl=US&ceid=US:en"),
    ("crypto", "https://news.google.com/rss/search?q=Bitcoin+OR+Ethereum+OR+Solana+crypto+market&hl=en-US&gl=US&ceid=US:en"),
    ("macro", "https://news.google.com/rss/search?q=Federal+Reserve+OR+CPI+inflation+OR+S%26P+500+markets&hl=en-US&gl=US&ceid=US:en"),
]

_CATALYSTS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CATALYSTS_TTL_SECONDS = 480.0  # 8 minutes


def _tag_catalyst_headline(title: str, feed_group: str) -> dict[str, Any]:
    stocks_hit = [sym for sym, pat in _STOCK_PATTERNS.items() if pat.search(title)]
    crypto_hit = [sym for sym, pat in _CRYPTO_PATTERNS.items() if pat.search(title)]
    is_ai = bool(_AI_INFRA_PATTERN.search(title))
    is_macro = bool(_MACRO_PATTERN.search(title)) or feed_group == "macro"

    speculative_beta = list(_AI_NARRATIVE_BETA) if is_ai else []

    if is_macro and not stocks_hit and not crypto_hit:
        impact = "macro"
    elif (stocks_hit or is_ai) and (crypto_hit or is_ai):
        impact = "both"
    elif stocks_hit:
        impact = "stocks"
    elif crypto_hit:
        impact = "crypto"
    else:
        impact = "macro" if is_macro else ("crypto" if feed_group == "crypto" else "stocks")

    return {
        "affected_stocks": stocks_hit,
        "affected_crypto": crypto_hit,
        "speculative_narrative_beta": speculative_beta,
        "narrative_disclaimer": (
            "Indirect correlation/sentiment beta only — NOT a direct partnership or token endorsement."
            if speculative_beta
            else None
        ),
        "impact_bucket": impact,
        "is_ai_catalyst": is_ai,
        "is_macro_catalyst": is_macro,
    }


def _parse_rss_items(xml_text: str, feed_group: str, max_items: int = 8) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items
    for item in root.findall(".//item")[:max_items]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        source = (source_el.text or "").strip() if source_el is not None else "Google News RSS"
        if not title:
            continue
        tags = _tag_catalyst_headline(title, feed_group)
        items.append({
            "feed": feed_group,
            "title": title,
            "source": source,
            "link": link,
            "published": pub_date,
            **tags,
        })
    return items


@router.get("/catalysts")
async def get_catalysts(
    query: Optional[str] = Query(None, description="Optional custom topic query (e.g. 'NVIDIA Anthropic')"),
    max_per_feed: int = Query(8, ge=2, le=15),
) -> dict[str, Any]:
    """
    Free public RSS catalyst monitor (8-minute TTL cache, $0 cost, zero API keys).
    Tags headlines against the FlatLine 10-stock basket + AI tickers (AMD, ORCL, ANT),
    the 9-coin crypto spot list, and clearly labeled speculative AI narrative beta tokens.
    """
    cache_key = f"{(query or '').strip().lower()}|{max_per_feed}"
    now_ts = time.monotonic()
    cached_entry = _CATALYSTS_CACHE.get(cache_key)
    if cached_entry and (now_ts - cached_entry[0]) < _CATALYSTS_TTL_SECONDS:
        hit = dict(cached_entry[1])
        hit["cached"] = True
        hit["cache_age_seconds"] = round(now_ts - cached_entry[0], 1)
        return hit

    feeds = list(_CATALYST_FEEDS)
    if query and query.strip():
        q_enc = urllib.parse.quote_plus(query.strip())
        feeds = [("custom", f"https://news.google.com/rss/search?q={q_enc}&hl=en-US&gl=US&ceid=US:en")] + feeds[:2]

    errors: dict[str, str] = {}
    headlines: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    client = _get_upgrades_client()
    if True:
        responses = await asyncio.gather(
            *[client.get(url) for _, url in feeds],
            return_exceptions=True,
        )
        for (feed_group, _), resp in zip(feeds, responses):
            if isinstance(resp, Exception):
                errors[feed_group] = str(resp)
                continue
            if resp.status_code != 200:
                errors[feed_group] = f"HTTP {resp.status_code}"
                continue
            for item in _parse_rss_items(resp.text, feed_group, max_items=max_per_feed):
                norm = item["title"].lower()
                if norm in seen_titles:
                    continue
                seen_titles.add(norm)
                headlines.append(item)

    payload = {
        "cached": False,
        "cache_age_seconds": 0.0,
        "ttl_seconds": int(_CATALYSTS_TTL_SECONDS),
        "tracked_stocks": FLATLINE_STOCKS + RELATED_AI_TICKERS,
        "tracked_crypto": FLATLINE_CRYPTO,
        "speculative_ai_beta_note": (
            "AI crypto beta tags (RENDER, NEAR, FIL, ICP) represent indirect narrative/sentiment "
            "correlation only — never direct corporate partnerships."
        ),
        "count": len(headlines),
        "headlines": headlines,
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _CATALYSTS_CACHE[cache_key] = (time.monotonic(), payload)
    return payload


# ---------------------------------------------------------------------------
# UPGRADE 6: SharpAPI Integration (75s TTL Cache) & Health Status
# ---------------------------------------------------------------------------

_SHARP_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SHARP_CACHE_TTL_SECONDS = 75.0  # Stays well under SharpAPI 12 req/min free limit


_SHARP_SPORT_LEAGUE_MAP: dict[str, tuple[str, Optional[str]]] = {
    "nba": ("basketball", "NBA"),
    "basketball_nba": ("basketball", "NBA"),
    "wnba": ("basketball", "WNBA"),
    "basketball_wnba": ("basketball", "WNBA"),
    "cbb": ("basketball", "NCAAB"),
    "ncaab": ("basketball", "NCAAB"),
    "ncaamb": ("basketball", "NCAAB"),
    "basketball_ncaab": ("basketball", "NCAAB"),
    "nfl": ("football", "NFL"),
    "americanfootball_nfl": ("football", "NFL"),
    "cfb": ("football", "NCAAF"),
    "ncaaf": ("football", "NCAAF"),
    "americanfootball_ncaaf": ("football", "NCAAF"),
    "nhl": ("hockey", "NHL"),
    "icehockey_nhl": ("hockey", "NHL"),
    "mlb": ("baseball", "MLB"),
    "baseball_mlb": ("baseball", "MLB"),
    "epl": ("soccer", "EPL"),
    "soccer_epl": ("soccer", "EPL"),
    "soccer": ("soccer", None),
    "tennis": ("tennis", None),
    "atp": ("tennis", "ATP"),
    "wta": ("tennis", "WTA"),
}


def _get_sharpapi_keys() -> list[str]:
    """
    Return deduplicated SharpAPI keys from environment variables only, in priority order:
    SHARP_API_KEY, SHARP_API_KEY_BACKUP, SHARP_API_KEY_2, SHARP_API_KEY_3, and SHARP_API_KEYS (CSV).
    """
    raw_candidates: list[str] = [
        os.getenv("SHARP_API_KEY", ""),
        os.getenv("SHARP_API_KEY_BACKUP", ""),
        os.getenv("SHARP_API_KEY_2", ""),
        os.getenv("SHARP_API_KEY_3", ""),
    ]
    csv_keys = os.getenv("SHARP_API_KEYS", "")
    if csv_keys:
        raw_candidates.extend(csv_keys.split(","))
    keys: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        cleaned = candidate.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            keys.append(cleaned)
    return keys


async def _fetch_sharpapi_odds(
    sport: Optional[str] = None,
    league: Optional[str] = None,
    market: Optional[str] = None,
    limit: int = 25,
) -> dict[str, Any]:
    """
    Fetch live sharp odds from https://api.sharpapi.io/api/v1/odds using SHARP_API_KEY*
    from os.getenv ONLY, failing over across backup keys on 401/403/429.
    Never logs, echoes, or returns any API key on success or error.
    """
    api_keys = _get_sharpapi_keys()
    if not api_keys:
        return {"ok": False, "configured": False, "keys_configured": 0, "odds": [], "note": "SHARP_API_KEY not configured; using fallback."}

    sport_in = sport.strip().lower() if sport and sport.strip() else ""
    league_in = league.strip() if league and league.strip() else ""
    market_in = market.strip().lower() if market and market.strip() else ""

    mapped_sport, mapped_league = _SHARP_SPORT_LEAGUE_MAP.get(sport_in, (sport_in, None))
    eff_sport = mapped_sport
    eff_league = league_in or (mapped_league or "")

    cache_key = f"{eff_sport or 'all'}|{eff_league.lower() or 'all'}|{market_in or 'all'}|{limit}"
    now_ts = time.monotonic()
    cached = _SHARP_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < _SHARP_CACHE_TTL_SECONDS:
        hit = dict(cached[1])
        hit["cached"] = True
        hit["cache_age_seconds"] = round(now_ts - cached[0], 1)
        return hit

    params: dict[str, Any] = {"limit": limit}
    if eff_sport:
        params["sport"] = eff_sport
    if eff_league:
        params["league"] = eff_league
    if market_in:
        params["market"] = market_in

    client = _get_upgrades_client()
    last_status: Optional[int] = None
    for key_slot, api_key in enumerate(api_keys):
        req_headers = {**HEADERS, "X-API-Key": api_key}
        sport_fallback_unfiltered = False
        try:
            resp = await client.get(f"{SHARP_API_BASE}/odds", params=params, headers=req_headers)
            if resp.status_code == 400 and (eff_sport or eff_league or market_in):
                # SharpAPI free-tier /odds rejects some filter combinations with HTTP 400; retry unfiltered once.
                resp = await client.get(f"{SHARP_API_BASE}/odds", params={"limit": limit}, headers=req_headers)
                sport_fallback_unfiltered = True
            last_status = resp.status_code
            if resp.status_code in (401, 403, 429):
                # Fail over to the next configured backup key.
                continue
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "configured": True,
                    "keys_configured": len(api_keys),
                    "odds": [],
                    "note": f"SharpAPI returned HTTP {resp.status_code}; fallback active.",
                }
            raw = resp.json()
            odds_list = raw.get("data") or raw.get("odds") or (raw if isinstance(raw, list) else [])
            result: dict[str, Any] = {
                "ok": True,
                "configured": True,
                "keys_configured": len(api_keys),
                "key_slot_used": key_slot,
                "cached": False,
                "cache_age_seconds": 0.0,
                "ttl_seconds": int(_SHARP_CACHE_TTL_SECONDS),
                "sport": eff_sport or "all",
                "league": eff_league or None,
                "market": market_in or None,
                "sport_fallback_unfiltered": sport_fallback_unfiltered,
                "count": len(odds_list),
                "odds": odds_list[:limit],
                "timestamp": int(time.time()),
            }
            if sport_fallback_unfiltered:
                result["note"] = f"SharpAPI rejected filter (sport='{eff_sport}', league='{eff_league}', market='{market_in}') with HTTP 400; returned unfiltered odds."
            _SHARP_CACHE[cache_key] = (time.monotonic(), result)
            return result
        except Exception:
            # Never leak request headers/key in exception text
            continue

    if last_status == 429:
        return {"ok": False, "configured": True, "keys_configured": len(api_keys), "odds": [], "note": "SharpAPI rate limit (429) on all configured keys; fallback active."}
    if last_status in (401, 403):
        return {"ok": False, "configured": True, "keys_configured": len(api_keys), "odds": [], "note": f"SharpAPI rejected all configured keys (HTTP {last_status}); fallback active."}
    return {"ok": False, "configured": True, "keys_configured": len(api_keys), "odds": [], "note": "SharpAPI request failed; fallback active."}


_SHARP_US_LEAGUE_PRIORITY = re.compile(
    r"\b(nba|nfl|cbb|ncaab|ncaamb|basketball_ncaab|cfb|ncaaf|americanfootball_ncaaf|nhl|icehockey_nhl|epl|premier league|soccer|tennis|atp|wta)\b",
    re.I,
)


def _rank_and_filter_sharp_odds(odds_list: list[Any], us_only: bool = False) -> tuple[list[Any], bool, Optional[str]]:
    """
    Prioritize active US target sports (NBA, NFL, CBB, CFB, NHL, Soccer/EPL, Tennis)
    ahead of non-US/minor leagues (e.g. cricket, AHL). Falls back gracefully to
    whatever SharpAPI returned if no prioritized leagues are present.
    """
    if not odds_list:
        return [], False, None

    us_hits: list[Any] = []
    other_hits: list[Any] = []
    for item in odds_list:
        if isinstance(item, dict):
            hay = " ".join(
                str(item.get(k) or "")
                for k in ("sport", "sport_key", "league", "league_name", "category", "event", "event_name")
            )
            if _SHARP_US_LEAGUE_PRIORITY.search(hay):
                us_hits.append(item)
            else:
                other_hits.append(item)
        else:
            other_hits.append(item)

    if us_hits:
        if us_only:
            return us_hits, True, f"Filtered to {len(us_hits)} prioritized US/target-sport rows."
        return us_hits + other_hits, False, f"Prioritized {len(us_hits)} US/target-sport rows ahead of {len(other_hits)} other rows."

    return odds_list, False, (
        "No prioritized US/target sports (NBA/NFL/CBB/CFB/NHL/Soccer/Tennis) appeared in SharpAPI's free-tier feed; "
        f"showing {len(odds_list)} raw returned row(s)."
    )


@router.get("/sharp/odds")
async def sharp_odds(
    sport: Optional[str] = Query(None, description="Optional sport/alias filter (e.g. nba, basketball, nfl, nhl, cbb, cfb, soccer, tennis)"),
    league: Optional[str] = Query(None, description="Optional SharpAPI league filter (e.g. NBA, NFL, NHL, NCAAB, NCAAF, EPL)"),
    market: Optional[str] = Query(None, description="Optional SharpAPI market filter (e.g. moneyline, spread, total)"),
    limit: int = Query(25, ge=1, le=100),
    us_only: bool = Query(False, description="When true, return only prioritized US/target sports if available"),
) -> dict[str, Any]:
    """Cached SharpAPI live sharp odds endpoint (75s TTL, US-sports prioritized, zero key leakage)."""
    res = dict(await _fetch_sharpapi_odds(sport=sport, league=league, market=market, limit=limit))
    odds_list = res.get("odds") or []
    ranked, filtered_flag, filter_note = _rank_and_filter_sharp_odds(odds_list, us_only=us_only)
    res["odds"] = ranked[:limit]
    res["count"] = len(res["odds"])
    res["filtered_to_us_sports"] = filtered_flag
    if filter_note:
        res["us_filter_note"] = filter_note
    return res


@router.get("/health/upgrades")
async def upgrades_health() -> dict[str, Any]:
    """Lightweight health metadata including PMXN-2026-6 rebate status & SharpAPI config flag."""
    rebate_active, rebate_note = get_pm_us_rebate_status()
    from ops_v9_0 import FLATLINE_VERSION
    sharp_keys = _get_sharpapi_keys()
    return {
        "ok": True,
        "version": FLATLINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "kalshi_use_demo": KALSHI_USE_DEMO,
        "kalshi_orders_path": KALSHI_V2_ORDERS_PATH,
        "pm_us_rebate_active": rebate_active,
        "pm_us_rebate_multiplier": round(1.0 - PM_US_REBATE_FRACTION, 2) if rebate_active else 1.0,
        "pm_us_rebate_note": rebate_note,
        "sharp_api_configured": bool(sharp_keys),
        "sharp_api_keys_configured": len(sharp_keys),
        "odds_api_configured": bool(os.getenv("ODDS_API_KEY", "").strip()),
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# UPGRADE 7: Kalshi v2 Single-Game Player Props (/props) & Sports Inventory
# ---------------------------------------------------------------------------

KALSHI_PROP_SERIES: dict[str, dict[str, list[str]]] = {
    "nba": {
        "pts": ["KXNBAPTS", "KXNBAPTSPROT"],
        "reb": ["KXNBAREB", "KXNBAREBPROT"],
        "ast": ["KXNBAAST", "KXNBAASTPROT"],
        "3pt": ["KXNBA3PT", "KXNBA3PTPROT"],
        "pra": ["KXNBAPRA", "KXNBAPRAPROT"],
        "blk": ["KXNBABLK", "KXNBABLKPROT"],
        "stl": ["KXNBASTL", "KXNBASTLPROT"],
    },
    "nfl": {
        "passyds": ["KXNFLPASSYDS", "KXNFLPASSYDSPROT"],
        "passtds": ["KXNFLPASSTDS", "KXNFLPASSTDSPROT"],
        "passatt": ["KXNFLPASSATT"],
        "passcomp": ["KXNFLPASSCOMP"],
        "passint": ["KXNFLPASSINT", "KXNFLPASSINTPROT"],
        "rshyds": ["KXNFLRSHYDS", "KXNFLRSHYDSPROT"],
        "rshatt": ["KXNFLRSHATT"],
        "recyds": ["KXNFLRECYDS", "KXNFLRECYDSPROT"],
        "rec": ["KXNFLREC", "KXNFLRECPROT"],
        "td": ["KXNFLTD", "KXNFLTDPROT"],
        "firsttd": ["KXNFLFIRSTTD"],
        "fg": ["KXNFLFG"],
    },
    "nhl": {
        "pts": ["KXNHLPTS"],
        "goal": ["KXNHLGOAL"],
        "ast": ["KXNHLAST"],
        "save": ["KXNHLSAVE"],
    },
}

_PRECISE_PROP_SERIES = {"nba": ["KXNBATOTALPRECISE"], "nfl": ["KXNFLPASSYDSPRECISE"]}


# ── Global process-wide Kalshi v2 rate limiter (v8.2) ──
# Prevents /arbs, /props, and /sports/inventory from bursting into Kalshi simultaneously
# from Azure Container Apps' shared outbound IP.
import random as _random

_KALSHI_GATE_LOCK: Optional[asyncio.Lock] = None
_KALSHI_NEXT_ALLOWED_MONO: float = 0.0
_KALSHI_MIN_SPACING_S: float = 0.25
_KALSHI_LAST_GOOD_SERIES: dict[str, Any] = {}  # series_key -> last successful response or (ev_n, mk_n)
_KALSHI_429_COUNT: int = 0
_KALSHI_PACE_SLEEP_MS: float = 0.0


def _get_kalshi_gate_lock() -> asyncio.Lock:
    global _KALSHI_GATE_LOCK
    if _KALSHI_GATE_LOCK is None:
        _KALSHI_GATE_LOCK = asyncio.Lock()
    return _KALSHI_GATE_LOCK


async def _kalshi_get_paced(
    client: httpx.AsyncClient,
    url: str,
    params: Optional[dict[str, Any]] = None,
    max_retries: int = 3,
) -> httpx.Response:
    """Process-wide paced GET for Kalshi v2 with Retry-After + exponential backoff + jitter."""
    global _KALSHI_NEXT_ALLOWED_MONO, _KALSHI_429_COUNT, _KALSHI_PACE_SLEEP_MS
    lock = _get_kalshi_gate_lock()
    last_resp: Optional[httpx.Response] = None
    for attempt in range(max_retries + 1):
        async with lock:
            now = time.monotonic()
            wait_s = _KALSHI_NEXT_ALLOWED_MONO - now
            if wait_s > 0:
                _KALSHI_PACE_SLEEP_MS += wait_s * 1000.0
                await asyncio.sleep(wait_s)
            _KALSHI_NEXT_ALLOWED_MONO = time.monotonic() + _KALSHI_MIN_SPACING_S
        resp = await client.get(url, params=params)
        last_resp = resp
        pace_s = compute_kalshi_rate_limit_sleep(resp.headers)
        if pace_s > 0:
            async with lock:
                _KALSHI_NEXT_ALLOWED_MONO = max(_KALSHI_NEXT_ALLOWED_MONO, time.monotonic() + pace_s)
        if resp.status_code != 429:
            return resp
        _KALSHI_429_COUNT += 1
        retry_after_raw = resp.headers.get("Retry-After")
        backoff_s = min(6.0, 0.8 * (2 ** attempt)) + _random.uniform(0.05, 0.35)
        if retry_after_raw:
            try:
                backoff_s = max(backoff_s, min(8.0, float(retry_after_raw)))
            except ValueError:
                pass
        async with lock:
            _KALSHI_NEXT_ALLOWED_MONO = max(_KALSHI_NEXT_ALLOWED_MONO, time.monotonic() + backoff_s)
        if attempt < max_retries:
            await asyncio.sleep(backoff_s)
    return last_resp  # type: ignore[return-value]


_PROPS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_PROPS_TTL_SECONDS = 120.0

_INVENTORY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_INVENTORY_TTL_SECONDS = 300.0
_INVENTORY_STALE_MAX_SECONDS = 3600.0
_INVENTORY_REFRESH_TASK: Optional[asyncio.Task[dict[str, Any]]] = None

_ESPN_INJURY_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_ESPN_INJURY_TTL_SECONDS = 180.0


def _parse_prop_subtitle(sub: str, title: str) -> tuple[str, Optional[float]]:
    """Parse Kalshi prop yes_sub_title like 'Onyeka Okongwu: 10+' -> ('Onyeka Okongwu', 10.0)."""
    text = (sub or title or "").strip()
    m = re.match(r"^([^:]+):\s*(\d+(?:\.\d+)?)\+?", text)
    if m:
        return m.group(1).strip(), float(m.group(2))
    return text, None


async def _get_espn_injury_map(client: httpx.AsyncClient, sport: str) -> dict[str, str]:
    """Return {player_name_lower: flag} cached 3 minutes to keep /props fast."""
    now_ts = time.monotonic()
    cached = _ESPN_INJURY_CACHE.get(sport)
    if cached and (now_ts - cached[0]) < _ESPN_INJURY_TTL_SECONDS:
        return cached[1]
    path = ESPN_SPORT_PATHS.get(sport)
    if not path:
        return {}
    mapping: dict[str, str] = {}
    try:
        resp = await client.get(f"{ESPN_BASE}/{path}/injuries")
        if resp.status_code == 200:
            for tb in (resp.json().get("injuries") or []):
                for inj in (tb.get("injuries") or []):
                    name = str((inj.get("athlete") or {}).get("displayName") or "").strip().lower()
                    status_l = str(inj.get("status") or "").strip().lower()
                    if not name:
                        continue
                    if any(k in status_l for k in INJURY_KILL_STATUSES):
                        mapping[name] = "KILL_SWITCH: DO NOT BUY DIP"
                    elif any(k in status_l for k in INJURY_WARN_STATUSES):
                        mapping[name] = "CAUTION: MONITOR PRE-TIP"
    except Exception:
        pass
    _ESPN_INJURY_CACHE[sport] = (now_ts, mapping)
    return mapping


@router.get("/props")
async def get_player_props(
    sport: Literal["all", "nba", "nfl", "nhl"] = Query("all"),
    stat: str = Query("all", description="all|pts|reb|ast|3pt|pra|blk|stl|passyds|passtds|rshyds|recyds|rec|td|firsttd|fg|goal|save"),
    limit: int = Query(100, ge=5, le=300),
    include_precise: bool = Query(False),
) -> dict[str, Any]:
    """
    Live Kalshi v2 single-game player props ranked by OddsJam-style priority score (0-100).
    Uses Semaphore(2) + 0.18s spacing + X-RateLimit-* pacing + 60s TTL cache.
    """
    stat_key = stat.strip().lower()
    cache_key = f"{sport}|{stat_key}|{limit}|{include_precise}"
    now_ts = time.monotonic()
    cached = _PROPS_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < _PROPS_TTL_SECONDS:
        hit = dict(cached[1])
        hit["cached"] = True
        hit["cache_age_seconds"] = round(now_ts - cached[0], 1)
        return hit

    target_sports = ["nba", "nfl", "nhl"] if sport == "all" else [sport]
    jobs: list[tuple[str, str, str]] = []
    for sp in target_sports:
        stat_map = KALSHI_PROP_SERIES.get(sp, {})
        for st_name, series_list in stat_map.items():
            if stat_key != "all" and st_name != stat_key:
                continue
            for st_ticker in series_list:
                jobs.append((sp, st_name, st_ticker))
        if include_precise and stat_key == "all":
            for st_ticker in _PRECISE_PROP_SERIES.get(sp, []):
                jobs.append((sp, "precise", st_ticker))

    if not jobs:
        return {
            "cached": False,
            "sport": sport,
            "stat": stat_key,
            "count": 0,
            "props": [],
            "errors": {},
            "note": f"No Kalshi v2 player-prop series matched sport={sport}, stat={stat_key}.",
            "timestamp": int(time.time()),
        }

    ka_sem = asyncio.Semaphore(4)
    errors: dict[str, str] = {}
    props: list[dict[str, Any]] = []

    client = _get_upgrades_client()
    if True:
        # Cross-check live ESPN injury flags per league in parallel
        inj_maps_list = await asyncio.gather(*[_get_espn_injury_map(client, sp) for sp in target_sports])
        inj_maps = dict(zip(target_sports, inj_maps_list))

        async def _fetch_prop_series(sp: str, st_name: str, st_ticker: str) -> tuple[str, str, str, Any]:
            url = f"{KALSHI_PROD_READ_BASE}/events"
            params = {
                "status": "open",
                "with_nested_markets": "true",
                "series_ticker": st_ticker,
                "limit": 12,
            }
            async with ka_sem:
                try:
                    resp = await _kalshi_get_paced(client, url, params=params, max_retries=2)
                    if resp.status_code == 200:
                        _KALSHI_LAST_GOOD_SERIES[f"props:{st_ticker}"] = resp
                    elif resp.status_code == 429 and f"props:{st_ticker}" in _KALSHI_LAST_GOOD_SERIES:
                        return sp, st_name, st_ticker, _KALSHI_LAST_GOOD_SERIES[f"props:{st_ticker}"]
                    return sp, st_name, st_ticker, resp
                except Exception as exc:
                    return sp, st_name, st_ticker, exc

        results = await asyncio.gather(*[_fetch_prop_series(sp, st_n, tk) for sp, st_n, tk in jobs])

    for sp, st_name, st_ticker, resp in results:
        if isinstance(resp, Exception):
            errors[st_ticker] = str(resp)
            continue
        if resp.status_code != 200:
            errors[st_ticker] = f"HTTP {resp.status_code}"
            continue
        is_prot = st_ticker.endswith("PROT")
        inj_map = inj_maps.get(sp, {})
        for ev in (resp.json().get("events") or []):
            ev_ticker = str(ev.get("event_ticker") or "")
            ev_title = str(ev.get("title") or "")
            if is_blocked_combo(ev_ticker, ev_title):
                continue
            for m in (ev.get("markets") or []):
                m_status = str(m.get("status") or "").lower()
                if m_status and m_status not in {"open", "active"}:
                    continue
                ticker = str(m.get("ticker") or "")
                if not ticker or is_blocked_combo(ticker):
                    continue
                sub = str(m.get("yes_sub_title") or "")
                title = str(m.get("title") or ev_title)
                player, line = _parse_prop_subtitle(sub, title)

                raw_bid = m.get("yes_bid_dollars") if m.get("yes_bid_dollars") is not None else m.get("yes_bid")
                raw_ask = m.get("yes_ask_dollars") if m.get("yes_ask_dollars") is not None else m.get("yes_ask")
                yes_bid = _to_price_prob(raw_bid) if raw_bid is not None else None
                yes_ask = _to_price_prob(raw_ask) if raw_ask is not None else None
                spread_cents = (
                    round((yes_ask - yes_bid) * 100.0, 1)
                    if (yes_bid is not None and yes_ask is not None and yes_ask >= yes_bid and yes_ask > 0)
                    else None
                )
                volume = float(m.get("volume_fp") if m.get("volume_fp") is not None else (m.get("volume") or 0.0))
                oi = float(m.get("open_interest_fp") if m.get("open_interest_fp") is not None else (m.get("open_interest") or 0.0))
                inj_flag = inj_map.get(player.lower(), "CLEAR")

                p_score, p_tier = compute_priority_score(
                    kind="prop",
                    market_width_cents=spread_cents,
                    is_protected=is_prot,
                    injury_flag=inj_flag,
                    volume=max(volume, oi),
                )
                vol_meta = classify_volume_tier(max(volume, oi), spread_cents)
                props.append({
                    "priority_score": p_score,
                    "priority_tier": p_tier,
                    "volume_tier": vol_meta["volume_tier"],
                    "execution_note": vol_meta["execution_note"],
                    "sport": sp,
                    "stat": st_name,
                    "series_ticker": st_ticker,
                    "event_ticker": ev_ticker,
                    "event_title": ev_title,
                    "ticker": ticker,
                    "player": player,
                    "line": line,
                    "side": "yes",
                    "yes_bid": yes_bid,
                    "yes_ask": yes_ask,
                    "market_width_cents": spread_cents,
                    "volume": round(volume, 2),
                    "open_interest": round(oi, 2),
                    "is_protected": is_prot,
                    "injury_flag": inj_flag,
                    "venue": "kalshi",
                })

    props.sort(key=lambda x: (x["priority_score"], x["volume"]), reverse=True)
    trimmed = props[:limit]
    payload = {
        "cached": False,
        "cache_age_seconds": 0.0,
        "ttl_seconds": int(_PROPS_TTL_SECONDS),
        "execution_mode": EXECUTION_MODE,
        "sport": sport,
        "stat": stat_key,
        "include_precise": include_precise,
        "total_scanned": len(props),
        "count": len(trimmed),
        "props": trimmed,
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _PROPS_CACHE[cache_key] = (time.monotonic(), payload)
    return payload


async def _refresh_sports_inventory() -> dict[str, Any]:
    t_total_0 = time.monotonic()
    k429_0 = _KALSHI_429_COUNT
    kpace_0 = _KALSHI_PACE_SLEEP_MS
    errors: dict[str, str] = {}
    ka_counts: dict[str, dict[str, int]] = {
        "games": {"events": 0, "markets": 0},
        "spreads_totals": {"events": 0, "markets": 0},
        "props_nba": {"events": 0, "markets": 0},
        "props_nfl": {"events": 0, "markets": 0},
        "props_nhl": {"events": 0, "markets": 0},
    }
    pm_prefixes: dict[str, int] = {k: 0 for k in ("aec", "atc", "asc", "tsc", "astatc", "aachc", "tec", "aqc")}
    pm_events_count = 0
    pm_markets_count = 0

    ka_sem = asyncio.Semaphore(2)
    client = _get_upgrades_client()
    pm_pages_ms = 0.0
    kalshi_series_ms = 0.0
    ka_timings: list[tuple[str, float, Optional[str]]] = []

    # Fetch all 4 Polymarket US event pages and all Kalshi counts concurrently
    async def _fetch_pm_page(offset: int) -> tuple[int, Any]:
        try:
            r = await client.get(
                f"{POLYMARKET_US_BASE}/events",
                params={"active": "true", "closed": "false", "limit": 200, "offset": offset},
            )
            return offset, r
        except Exception as exc:
            return offset, exc

    group_series: list[tuple[str, str]] = (
        [("games", s) for s in KALSHI_SERIES_BY_CATEGORY["sports"][:7]]
        + [("spreads_totals", s) for s in list(KALSHI_SPREAD_TOTAL_SERIES.keys())[:6]]
        + [("props_nba", s) for s in ("KXNBAPTS", "KXNBAREB", "KXNBAAST", "KXNBA3PT", "KXNBAPRA")]
        + [("props_nfl", s) for s in ("KXNFLPASSYDS", "KXNFLRSHYDS", "KXNFLRECYDS", "KXNFLTD", "KXNFLREC")]
        + [("props_nhl", s) for s in ("KXNHLPTS", "KXNHLGOAL", "KXNHLAST", "KXNHLSAVE")]
    )

    async def _count_series(group: str, st: str) -> tuple[str, str, int, int, Optional[str]]:
        async with ka_sem:
            t_s0 = time.monotonic()
            try:
                r = await _kalshi_get_paced(
                    client,
                    f"{KALSHI_PROD_READ_BASE}/events",
                    params={"status": "open", "with_nested_markets": "true", "series_ticker": st, "limit": 25},
                    max_retries=2,
                )
                if r.status_code != 200:
                    cached_pair = _KALSHI_LAST_GOOD_SERIES.get(f"inv:{st}")
                    err = f"HTTP {r.status_code} (stale_cache)" if cached_pair is not None else f"HTTP {r.status_code}"
                    ka_timings.append((st, (time.monotonic() - t_s0) * 1000.0, err))
                    if cached_pair is not None:
                        return group, st, cached_pair[0], cached_pair[1], err
                    return group, st, 0, 0, err
                evs = r.json().get("events") or []
                ev_n, mk_n = len(evs), sum(len(e.get("markets") or []) for e in evs)
                _KALSHI_LAST_GOOD_SERIES[f"inv:{st}"] = (ev_n, mk_n)
                ka_timings.append((st, (time.monotonic() - t_s0) * 1000.0, None))
                return group, st, ev_n, mk_n, None
            except Exception as exc:
                cached_pair = _KALSHI_LAST_GOOD_SERIES.get(f"inv:{st}")
                err = f"{exc} (stale_cache)" if cached_pair is not None else str(exc)
                ka_timings.append((st, (time.monotonic() - t_s0) * 1000.0, err))
                if cached_pair is not None:
                    return group, st, cached_pair[0], cached_pair[1], err
                return group, st, 0, 0, err

    async def _run_pm_pages() -> list[tuple[int, Any]]:
        nonlocal pm_pages_ms
        t_pm0 = time.monotonic()
        res = await asyncio.gather(*[_fetch_pm_page(off) for off in range(0, 800, 200)])
        pm_pages_ms = round((time.monotonic() - t_pm0) * 1000.0, 1)
        return list(res)

    async def _run_kalshi_series() -> list[tuple[str, str, int, int, Optional[str]]]:
        nonlocal kalshi_series_ms
        t_ka0 = time.monotonic()
        res = await asyncio.gather(*[_count_series(g, s) for g, s in group_series])
        kalshi_series_ms = round((time.monotonic() - t_ka0) * 1000.0, 1)
        return list(res)

    pm_pages, counts = await asyncio.gather(_run_pm_pages(), _run_kalshi_series())

    seen_pm: set[str] = set()
    for offset, res in pm_pages:
        if isinstance(res, Exception):
            errors[f"pm_offset_{offset}"] = str(res)
            continue
        if res.status_code != 200:
            errors[f"pm_offset_{offset}"] = f"HTTP {res.status_code}"
            continue
        evs = res.json().get("events") or []
        for ev in evs:
            slug = str(ev.get("slug") or "")
            if not slug or slug in seen_pm:
                continue
            seen_pm.add(slug)
            if str(ev.get("category") or "").lower() != "sports":
                continue
            pm_events_count += 1
            for m in (ev.get("markets") or []):
                mslug = str(m.get("slug") or "").lower()
                if not mslug or is_blocked_combo(mslug):
                    continue
                pm_markets_count += 1
                pfx = mslug.split("-")[0]
                if pfx in pm_prefixes:
                    pm_prefixes[pfx] += 1

    for g, st, ev_n, mk_n, err in counts:
        if err:
            errors[f"ka_{st}"] = err
            if "stale_cache" not in err:
                continue
        ka_counts[g]["events"] += ev_n
        ka_counts[g]["markets"] += mk_n

    slowest_ka = max(ka_timings, key=lambda x: x[1]) if ka_timings else None
    ka_err_count = sum(1 for _, _, err in ka_timings if err)
    total_ms = round((time.monotonic() - t_total_0) * 1000.0, 1)
    payload = {
        "cached": False,
        "stale_while_revalidate": False,
        "cache_age_seconds": 0.0,
        "ttl_seconds": int(_INVENTORY_TTL_SECONDS),
        "kalshi": ka_counts,
        "polymarket_us": {
            "sports_events": pm_events_count,
            "sports_markets": pm_markets_count,
            "market_prefixes": pm_prefixes,
            "single_game_player_props_available": False,
            "note": "Polymarket US lists season-long leaders/totals broadly; single-game player props are primarily on Kalshi v2.",
        },
        "timings_ms": {
            "total_ms": total_ms,
            "pm_pages_ms": pm_pages_ms,
            "kalshi_series_ms": kalshi_series_ms,
            "kalshi_series_count": len(ka_timings),
            "kalshi_err_count": ka_err_count,
            "kalshi_429_retries": _KALSHI_429_COUNT - k429_0,
            "kalshi_pace_sleep_ms": round(_KALSHI_PACE_SLEEP_MS - kpace_0, 1),
            "kalshi_slowest_series": (
                {"series": slowest_ka[0], "ms": round(slowest_ka[1], 1)} if slowest_ka else None
            ),
        },
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _INVENTORY_CACHE["inv"] = (time.monotonic(), payload)
    return payload


@router.get("/sports/inventory")
async def sports_inventory() -> dict[str, Any]:
    """
    Live open event & market counts across Kalshi v2 (games, spreads/totals,
    player props by league) and Polymarket US (aec, atc, asc, tsc, astatc, aachc, tec, aqc).
    Cached 300s with stale-while-revalidate up to 3600s so callers avoid cold-refresh stalls.
    """
    global _INVENTORY_REFRESH_TASK
    now_ts = time.monotonic()
    cached = _INVENTORY_CACHE.get("inv")
    if cached:
        age = now_ts - cached[0]
        if age < _INVENTORY_TTL_SECONDS:
            hit = dict(cached[1])
            hit["cached"] = True
            hit["stale_while_revalidate"] = False
            hit["cache_age_seconds"] = round(age, 1)
            return hit
        if age < _INVENTORY_STALE_MAX_SECONDS:
            if _INVENTORY_REFRESH_TASK is None or _INVENTORY_REFRESH_TASK.done():
                _INVENTORY_REFRESH_TASK = asyncio.create_task(_refresh_sports_inventory())
            hit = dict(cached[1])
            hit["cached"] = True
            hit["stale_while_revalidate"] = True
            hit["cache_age_seconds"] = round(age, 1)
            return hit

    if _INVENTORY_REFRESH_TASK is None or _INVENTORY_REFRESH_TASK.done():
        _INVENTORY_REFRESH_TASK = asyncio.create_task(_refresh_sports_inventory())
    return await _INVENTORY_REFRESH_TASK


# ── Extended Cross-Venue Scanner (v8.3): Spreads/Totals + Season Leaders ──
_EXT_ARBS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_EXT_ARBS_TTL_SECONDS = 180.0


def _norm_tokens(s: str) -> set[str]:
    stop = {"will", "the", "who", "win", "in", "of", "for", "and", "or", "to", "a", "an", "most", "season", "total", "over", "under", "points", "yards", "upcoming", "event", "game", "match", "basketball", "football", "hockey", "scheduled", "december", "january", "2026", "2027"}
    return {w for w in re.findall(r"[a-z0-9]+", str(s or "").lower()) if len(w) >= 3 and w not in stop}


@router.get("/arbs/extended")
async def get_extended_arbs(include_leaders: bool = Query(True)) -> dict[str, Any]:
    """
    Scan Kalshi v2 spreads/totals + season leaders against Polymarket US asc/tsc/aachc markets.
    Paced via global _kalshi_get_paced (zero 429 bursts, stale-cache safe, paper-mode only).
    """
    cache_key = f"ext|{include_leaders}"
    now_ts = time.monotonic()
    cached = _EXT_ARBS_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < _EXT_ARBS_TTL_SECONDS:
        hit = dict(cached[1])
        hit["cached"] = True
        hit["cache_age_seconds"] = round(now_ts - cached[0], 1)
        return hit

    errors: dict[str, str] = {}
    pm_spreads_totals: list[dict[str, Any]] = []
    pm_leaders: list[dict[str, Any]] = []
    ka_spreads_totals: list[dict[str, Any]] = []
    ka_leaders: list[dict[str, Any]] = []

    client = _get_upgrades_client()
    if True:
        # 1) Polymarket US open sports markets (asc/tsc spreads+totals, aachc season leaders)
        seen_pm: set[str] = set()
        for offset in range(0, 600, 200):
            try:
                r = await client.get(
                    f"{POLYMARKET_US_BASE}/events",
                    params={"active": "true", "closed": "false", "limit": 200, "offset": offset},
                )
                if r.status_code != 200:
                    errors[f"pm_offset_{offset}"] = f"HTTP {r.status_code}"
                    break
                evs = r.json().get("events") or []
                if not evs:
                    break
                for ev in evs:
                    if str(ev.get("category") or "").lower() != "sports":
                        continue
                    for m in (ev.get("markets") or []):
                        slug = str(m.get("slug") or "")
                        if not slug or slug in seen_pm or is_blocked_combo(slug):
                            continue
                        seen_pm.add(slug)
                        pfx = slug.lower().split("-")[0]
                        title = str(m.get("question") or ev.get("title") or slug)
                        row = {"slug": slug, "title": title, "tokens": _norm_tokens(title), "line": m.get("line"), "prefix": pfx}
                        if pfx in ("asc", "tsc"):
                            pm_spreads_totals.append(row)
                        elif include_leaders and pfx == "aachc":
                            pm_leaders.append(row)
            except Exception as exc:
                errors[f"pm_offset_{offset}"] = str(exc)
                break

        # 2) Kalshi v2 spreads/totals + leader series behind global pacing
        st_series = list(KALSHI_SPREAD_TOTAL_SERIES.keys())[:6]
        for st in st_series:
            try:
                r = await _kalshi_get_paced(
                    client,
                    f"{KALSHI_PROD_READ_BASE}/events",
                    params={"status": "open", "with_nested_markets": "true", "series_ticker": st, "limit": 15},
                    max_retries=2,
                )
                if r.status_code != 200:
                    errors[f"ka_{st}"] = f"HTTP {r.status_code}"
                    continue
                for ev in (r.json().get("events") or []):
                    for m in (ev.get("markets") or [])[:6]:
                        tk = str(m.get("ticker") or "")
                        if not tk or is_blocked_combo(tk):
                            continue
                        title = str(ev.get("title") or m.get("title") or tk)
                        ka_spreads_totals.append({"ticker": tk, "series": st, "title": title, "tokens": _norm_tokens(title), "strike": m.get("floor_strike")})
            except Exception as exc:
                errors[f"ka_{st}"] = str(exc)

        if include_leaders:
            for st in ("KXNBAPTSLEADER", "KXNFLCAREERPASSYDS", "KXNFLCAREERRSHYDS", "KXNFLCAREERRECYDS"):
                try:
                    r = await _kalshi_get_paced(
                        client,
                        f"{KALSHI_PROD_READ_BASE}/events",
                        params={"status": "open", "with_nested_markets": "true", "series_ticker": st, "limit": 10},
                        max_retries=2,
                    )
                    if r.status_code != 200:
                        continue
                    for ev in (r.json().get("events") or []):
                        for m in (ev.get("markets") or [])[:15]:
                            tk = str(m.get("ticker") or "")
                            if not tk or is_blocked_combo(tk):
                                continue
                            title = str(m.get("yes_sub_title") or ev.get("title") or tk)
                            ka_leaders.append({"ticker": tk, "series": st, "title": title, "tokens": _norm_tokens(title)})
                except Exception as exc:
                    errors[f"ka_{st}"] = str(exc)

    # Match candidates by exact token overlap (high precision: >=3 shared tokens for spreads/totals, >=2 for leaders)
    candidate_pairs: list[dict[str, Any]] = []
    for k in ka_spreads_totals:
        if not k["tokens"]:
            continue
        for pm in pm_spreads_totals:
            overlap = k["tokens"] & pm["tokens"]
            if len(overlap) >= 3:
                candidate_pairs.append({
                    "kind": "spread_or_total",
                    "kalshi_ticker": k["ticker"],
                    "kalshi_title": k["title"],
                    "polymarket_slug": pm["slug"],
                    "polymarket_title": pm["title"],
                    "shared_tokens": sorted(overlap)[:6],
                })
                if len(candidate_pairs) >= 50:
                    break
        if len(candidate_pairs) >= 50:
            break

    leader_pairs: list[dict[str, Any]] = []
    if include_leaders:
        for k in ka_leaders:
            if not k["tokens"]:
                continue
            for pm in pm_leaders:
                overlap = k["tokens"] & pm["tokens"]
                if len(overlap) >= 2:
                    leader_pairs.append({
                        "kind": "season_leader",
                        "kalshi_ticker": k["ticker"],
                        "kalshi_title": k["title"],
                        "polymarket_slug": pm["slug"],
                        "polymarket_title": pm["title"],
                        "shared_tokens": sorted(overlap)[:6],
                    })
                    if len(leader_pairs) >= 50:
                        break
            if len(leader_pairs) >= 50:
                break

    rebate_active, rebate_note = get_pm_us_rebate_status()
    payload = {
        "cached": False,
        "cache_age_seconds": 0.0,
        "ttl_seconds": int(_EXT_ARBS_TTL_SECONDS),
        "pm_us_rebate_active": rebate_active,
        "pm_us_rebate_multiplier": round(1.0 - PM_US_REBATE_FRACTION, 2) if rebate_active else 1.0,
        "pm_us_rebate_note": rebate_note,
        "scanned": {
            "kalshi_spreads_totals": len(ka_spreads_totals),
            "pm_spreads_totals": len(pm_spreads_totals),
            "kalshi_leaders": len(ka_leaders),
            "pm_leaders": len(pm_leaders),
        },
        "spread_total_candidates": candidate_pairs,
        "leader_candidates": leader_pairs,
        "errors": errors,
        "timestamp": int(time.time()),
    }
    _EXT_ARBS_CACHE[cache_key] = (time.monotonic(), payload)
    return payload
