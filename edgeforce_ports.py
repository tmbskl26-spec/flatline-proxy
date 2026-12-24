"""FlatLine Pro v9.32 — High-ROI Quant Modules Ported from Edgeforce-AI.

Unifies the sharpest risk-adjusted engines from Edgeforce-AI with FlatLine's
exact live fee_engine.py and live Kalshi v2 / Polymarket US feeds:
  1. POST /analyze/3way-dip          (exact 3-way Home/Draw/Away complete-set payoff math)
  2. GET  /scanner/soccer-3way-arb   (live Kalshi KXEPLGAME/KXLALIGAGAME/KXUCLGAME scanner)
  3. POST /scalp/plan                (strict highest-cost-basis scalp planner + staleness/kill gates)
  4. POST /analytics/brier-skill     (V61-inspired Brier Skill vs market + ECE calibration gate)
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from fee_engine import compute_venue_fee_usd, fee_meta_summary, infer_series_maker_fee
from hedge_ev_v9_4 import HEADERS, HTTP_TIMEOUT, KALSHI_BASE, _get_series_fee_info, _to_cents

router = APIRouter(tags=["flatline-v9-32-edgeforce-ports"])

DEFAULT_SOCCER_3WAY_SERIES = "KXEPLGAME,KXLALIGAGAME,KXUCLGAME"

_PORTS_CLIENT: httpx.AsyncClient | None = None
_PORTS_LIMITS = httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=30.0)


def _get_ports_client() -> httpx.AsyncClient:
    global _PORTS_CLIENT
    if _PORTS_CLIENT is None or _PORTS_CLIENT.is_closed:
        _PORTS_CLIENT = httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS, limits=_PORTS_LIMITS)
    return _PORTS_CLIENT


# ---------------------------------------------------------------------------
# 1. Three-Way Soccer Complete-Set Dip / Arb Analyzer
# ---------------------------------------------------------------------------

class ThreeWayQuote(BaseModel):
    outcome: Literal["home", "draw", "away"]
    venue: Literal["kalshi", "polymarket_us"] = "kalshi"
    price: float = Field(..., gt=0.0, lt=1.0, description="Contract price in dollars (0..1)")
    filled_contracts: int = Field(..., ge=0)
    fee_mode: Literal["maker", "taker"] = "maker"
    fee_per_contract: float | None = Field(None, ge=0.0, description="Optional explicit fee override (USD/contract)")
    series: str | None = Field("KXEPLGAME", description="Kalshi series for automatic fee lookup")


class ThreeWayAnalyzeRequest(BaseModel):
    quotes: list[ThreeWayQuote]
    settlement_equivalent: bool = Field(
        True,
        description="Must be True only when draw/OT/void rules are verified identical across all 3 legs.",
    )


def analyze_three_way_dip(
    quotes: list[dict[str, Any]],
    settlement_equivalent: bool,
) -> dict[str, Any]:
    """Exact complete-set payoff & partial-exposure check for 3 mutually exclusive outcomes."""
    warning = (
        "A limit price touch is not a fill. Verify maker/taker fees, partial fills, "
        "venue settlement (90-min vs ET/pens/void), and capital lockup before execution."
    )

    def _empty(status: str, reason: str) -> dict[str, Any]:
        return {
            "status": status,
            "reason": reason,
            "complete_sets": 0,
            "cost_usd": 0.0,
            "fees_usd": 0.0,
            "payout_by_outcome": {"home": 0.0, "draw": 0.0, "away": 0.0},
            "profit_by_outcome": {"home": 0.0, "draw": 0.0, "away": 0.0},
            "worst_case_profit_usd": 0.0,
            "roi_pct": 0.0,
            "guaranteed_profit": False,
            "warning": warning,
        }

    if not settlement_equivalent:
        return _empty("invalid", "settlement_not_equivalent")
    if not isinstance(quotes, list) or len(quotes) != 3:
        return _empty("invalid", "requires_exactly_3_outcomes")
    outcomes = {str(q.get("outcome") or "") for q in quotes}
    if outcomes != {"home", "draw", "away"}:
        return _empty("invalid", "outcomes_must_be_home_draw_away")

    cost = 0.0
    fees = 0.0
    payout: dict[str, float] = {"home": 0.0, "draw": 0.0, "away": 0.0}
    fills: list[int] = []
    for q in quotes:
        px = float(q.get("price") or 0.0)
        qty = int(q.get("filled_contracts") or 0)
        ven = str(q.get("venue") or "kalshi")
        if ven not in ("kalshi", "polymarket_us") or not (0.0 < px < 1.0) or qty < 0:
            return _empty("invalid", "invalid_quote_values")
        if q.get("fee_per_contract") is not None:
            leg_fee = float(q["fee_per_contract"]) * qty
        else:
            leg_fee = compute_venue_fee_usd(
                ven,
                qty,
                px,
                str(q.get("fee_mode") or "maker"),
                series=q.get("series"),
            )
        cost += px * qty
        fees += leg_fee
        payout[str(q["outcome"])] = float(qty)
        fills.append(qty)

    profit = {k: round(payout[k] - cost - fees, 4) for k in ("home", "draw", "away")}
    worst = round(min(profit.values()), 4)
    complete_sets = min(fills)
    equal_fill = all(f == complete_sets for f in fills)
    total_capital = cost + fees
    roi_pct = round((worst / total_capital) * 100.0, 2) if total_capital > 0 else 0.0
    return {
        "status": "complete" if equal_fill else "partial_exposure",
        "reason": "complete_set_locked" if (equal_fill and complete_sets > 0 and worst > 0) else ("unhedged_leg_imbalance" if not equal_fill else "non_positive_worst_case"),
        "complete_sets": complete_sets,
        "cost_usd": round(cost, 4),
        "fees_usd": round(fees, 4),
        "payout_by_outcome": payout,
        "profit_by_outcome": profit,
        "worst_case_profit_usd": worst,
        "roi_pct": roi_pct,
        "guaranteed_profit": bool(equal_fill and complete_sets > 0 and worst > 0),
        "warning": warning,
    }


@router.post("/analyze/3way-dip")
async def post_analyze_3way_dip(req: ThreeWayAnalyzeRequest) -> dict[str, Any]:
    """Evaluate a 3-way mutually exclusive complete-set position with exact fee_engine.py fees."""
    res = analyze_three_way_dip(
        [q.model_dump() for q in req.quotes],
        settlement_equivalent=req.settlement_equivalent,
    )
    return {"ok": True, **res, "timestamp": int(time.time())}


@router.get("/scanner/soccer-3way-arb")
async def scan_soccer_3way_arb(
    series: str = Query(DEFAULT_SOCCER_3WAY_SERIES, description="Comma-separated Kalshi 3-way soccer series"),
    min_volume: float = Query(25.0, ge=0.0, le=1_000_000.0),
    maker_edge_cents_floor: float = Query(2.0, ge=0.0, le=20.0, description="Flag maker complete-set candidates when total cost <= 100 - floor"),
    limit_per_series: int = Query(30, ge=5, le=100),
) -> dict[str, Any]:
    """Scan live Kalshi 3-way soccer events (Home/Draw/Away) for taker arbs and maker complete-sets."""
    target_series = [s.strip().upper() for s in series.split(",") if s.strip()]
    client = _get_ports_client()

    async def _scan_one(ser: str) -> list[dict[str, Any]]:
        fee_info, r = await asyncio.gather(
            _get_series_fee_info(client, ser),
            client.get(
                f"{KALSHI_BASE}/events",
                params={"series_ticker": ser, "status": "open", "with_nested_markets": "true", "limit": limit_per_series},
            ),
        )
        if r.status_code != 200:
            return []
        fm = float(fee_info.get("fee_multiplier") or 1.0)
        has_mf = bool(fee_info.get("has_maker_fee"))
        rows: list[dict[str, Any]] = []
        for ev in (r.json() or {}).get("events") or []:
            mkts = [m for m in (ev.get("markets") or []) if str(m.get("status") or "").lower() in ("open", "active")]
            if len(mkts) != 3:
                continue
            bids: list[float] = []
            asks: list[float] = []
            vols: list[float] = []
            legs: list[dict[str, Any]] = []
            valid = True
            for m in mkts:
                yb = _to_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
                ya = _to_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
                vol = float(m.get("volume_fp") or m.get("volume") or 0.0)
                if yb is None or ya is None or yb <= 0 or ya >= 100 or vol < min_volume:
                    valid = False
                    break
                bids.append(yb)
                asks.append(ya)
                vols.append(vol)
                legs.append({
                    "ticker": str(m.get("ticker") or ""),
                    "label": str(m.get("yes_sub_title") or m.get("title") or "")[:40],
                    "yes_bid_cents": yb,
                    "yes_ask_cents": ya,
                    "volume": round(vol, 0),
                })
            if not valid:
                continue

            # Evaluate 100-contract complete set under both taker (asks) and maker (bids)
            qty = 100
            taker_cost_c = sum(asks)
            taker_fees_usd = sum(
                compute_venue_fee_usd("kalshi", qty, a / 100.0, "taker", fee_multiplier=fm)
                for a in asks
            )
            taker_net_usd = round(qty - (taker_cost_c / 100.0 * qty) - taker_fees_usd, 2)

            maker_cost_c = sum(bids)
            maker_fees_usd = sum(
                compute_venue_fee_usd("kalshi", qty, b / 100.0, "maker", fee_multiplier=fm, has_maker_fee=has_mf)
                for b in bids
            )
            maker_net_usd = round(qty - (maker_cost_c / 100.0 * qty) - maker_fees_usd, 2)
            maker_eff_cost_c = round(maker_cost_c + maker_fees_usd, 2)

            signal = "NONE"
            if taker_net_usd > 0:
                signal = "VERIFIED_3WAY_TAKER_ARB"
            elif maker_eff_cost_c <= (100.0 - maker_edge_cents_floor) and maker_net_usd > 0:
                signal = "MAKER_COMPLETE_SET_CANDIDATE"

            rows.append({
                "series": ser,
                "event_ticker": str(ev.get("event_ticker") or ""),
                "title": str(ev.get("title") or "")[:80],
                "signal": signal,
                "sum_yes_ask_cents": round(taker_cost_c, 2),
                "taker_fees_per_100_usd": round(taker_fees_usd, 2),
                "taker_net_per_100_usd": taker_net_usd,
                "sum_yes_bid_cents": round(maker_cost_c, 2),
                "maker_fees_per_100_usd": round(maker_fees_usd, 2),
                "maker_net_per_100_usd": maker_net_usd,
                "min_leg_volume": round(min(vols), 0),
                "fee_meta": fee_meta_summary(ser, fee_info),
                "legs": legs,
            })
        return rows

    batches = await asyncio.gather(*[_scan_one(s) for s in target_series])
    items = [r for b in batches for r in b]
    items.sort(key=lambda x: (
        0 if x["signal"] == "VERIFIED_3WAY_TAKER_ARB" else (1 if x["signal"] == "MAKER_COMPLETE_SET_CANDIDATE" else 2),
        -x["taker_net_per_100_usd"],
        -x["maker_net_per_100_usd"],
    ))
    arbs = [x for x in items if x["signal"] == "VERIFIED_3WAY_TAKER_ARB"]
    maker_sets = [x for x in items if x["signal"] == "MAKER_COMPLETE_SET_CANDIDATE"]
    return {
        "ok": True,
        "series_scanned": target_series,
        "events_evaluated": len(items),
        "taker_arbs_count": len(arbs),
        "maker_complete_sets_count": len(maker_sets),
        "opportunities": (arbs + maker_sets)[:20],
        "tightest_all": items[:10],
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 2. Strict Highest-Cost-Basis Scalp Planner (Edgeforce-AI Safety Gates)
# ---------------------------------------------------------------------------

class ScalpPlanRequest(BaseModel):
    model_config = {"protected_namespaces": ()}
    venue: Literal["kalshi", "polymarket_us"] = "kalshi"
    market_id: str = Field(..., min_length=2)
    series: str | None = None
    side: Literal["yes", "no"] = "yes"
    fair_probability: float = Field(..., gt=0.0, lt=1.0)
    best_bid: float = Field(..., gt=0.0, lt=1.0)
    best_ask: float = Field(..., gt=0.0, lt=1.0)
    buy_limit: float = Field(..., gt=0.0, lt=1.0)
    buy_fee_mode: Literal["maker", "taker"] = "maker"
    sell_fee_mode: Literal["maker", "taker"] = "maker"
    owned_contracts: int = Field(0, ge=0)
    open_sell_contracts: int = Field(0, ge=0)
    confirmed_buy_fill_contracts: int = Field(0, ge=0)
    acquisition_fill_prices: list[float] = Field(
        default_factory=list,
        description="Confirmed fill prices for currently owned contracts; uses max() for conservative exit.",
    )
    minimum_net_profit_per_contract: float = Field(0.01, ge=0.0, le=0.50)
    minimum_entry_edge: float = Field(0.02, ge=0.0, le=0.50)
    max_spread: float = Field(0.08, ge=0.01, le=0.50)
    market_data_age_ms: float = Field(0.0, ge=0.0)
    max_data_age_ms: float = Field(30_000.0, gt=0.0)
    market_open: bool = True
    trading_halted: bool = False
    kill_switch: bool = False
    model_validated: bool = True
    fee_multiplier: float = Field(1.0, ge=0.0, le=5.0)
    has_maker_fee: bool | None = None


def plan_strict_scalp(req: ScalpPlanRequest) -> dict[str, Any]:
    """Plan a fee-adjusted maker scalp enforcing staleness, kill-switch & highest-cost-basis exit."""
    reasons: list[str] = []

    def _blocked() -> dict[str, Any]:
        return {
            "status": "blocked",
            "reasons": reasons,
            "entry_limit": None,
            "exit_limit": None,
            "sell_quantity": 0,
            "basis_price": None,
            "buy_fee_per_contract": None,
            "sell_fee_per_contract": None,
            "expected_net_per_contract": None,
        }

    if req.kill_switch:
        reasons.append("kill_switch_active")
    if not req.market_open or req.trading_halted:
        reasons.append("market_unavailable")
    if req.best_bid > req.best_ask:
        reasons.append("crossed_book")
    if req.open_sell_contracts > req.owned_contracts:
        reasons.append("oversubscribed_inventory")
    if req.market_data_age_ms > req.max_data_age_ms:
        reasons.append("stale_market_data")
    if not req.model_validated:
        reasons.append("uncalibrated_model")
    if reasons:
        return _blocked()

    spread = round(req.best_ask - req.best_bid, 4)
    if spread > req.max_spread:
        reasons.append("spread_too_wide")

    ser = req.series or req.market_id
    has_mf = (infer_series_maker_fee(ser) if req.has_maker_fee is None else req.has_maker_fee) if req.venue == "kalshi" else False
    buy_fee = compute_venue_fee_usd(
        req.venue, 1.0, req.buy_limit, req.buy_fee_mode,
        fee_multiplier=req.fee_multiplier, has_maker_fee=has_mf, series=ser,
    )
    entry_edge = req.fair_probability - req.buy_limit - buy_fee
    if entry_edge < req.minimum_entry_edge:
        reasons.append("insufficient_entry_edge")

    # Conservative cost basis: max confirmed acquisition price if provided, else buy_limit
    valid_fills = [float(p) for p in req.acquisition_fill_prices if 0.0 < float(p) < 1.0]
    basis_price = max(valid_fills) if valid_fills else req.buy_limit

    # Compute exit limit iterating once for price-dependent quadratic sell fee
    approx_exit = min(0.99, basis_price + buy_fee + req.minimum_net_profit_per_contract)
    sell_fee = compute_venue_fee_usd(
        req.venue, 1.0, approx_exit, req.sell_fee_mode,
        fee_multiplier=req.fee_multiplier, has_maker_fee=has_mf, series=ser,
    )
    min_exit = basis_price + buy_fee + sell_fee + req.minimum_net_profit_per_contract
    exit_limit = math.ceil(min_exit * 100.0 - 1e-9) / 100.0
    if exit_limit >= 1.0:
        reasons.append("unreachable_profitable_exit")

    sell_fee_final = compute_venue_fee_usd(
        req.venue, 1.0, min(0.99, exit_limit), req.sell_fee_mode,
        fee_multiplier=req.fee_multiplier, has_maker_fee=has_mf, series=ser,
    )
    sell_qty = min(max(0, req.owned_contracts - req.open_sell_contracts), req.confirmed_buy_fill_contracts)
    if reasons:
        return _blocked()

    expected_net = round(exit_limit - basis_price - buy_fee - sell_fee_final, 4)
    return {
        "status": "paper_approved",
        "reasons": [],
        "entry_limit": round(req.buy_limit, 4),
        "exit_limit": round(exit_limit, 4),
        "sell_quantity": sell_qty,
        "basis_price": round(basis_price, 4),
        "entry_edge": round(entry_edge, 4),
        "buy_fee_per_contract": round(buy_fee, 6),
        "sell_fee_per_contract": round(sell_fee_final, 6),
        "expected_net_per_contract": expected_net,
        "spread": spread,
        "execution_mode": "paper_only",
    }


@router.post("/scalp/plan")
async def post_scalp_plan(req: ScalpPlanRequest) -> dict[str, Any]:
    """Validate and price a strict highest-cost-basis scalp plan (paper/research only)."""
    return {"ok": True, **plan_strict_scalp(req), "timestamp": int(time.time())}


# ---------------------------------------------------------------------------
# 3. Brier Skill & Calibration Error Gate (Edgeforce-AI V61 Shadow League)
# ---------------------------------------------------------------------------

class SettledPrediction(BaseModel):
    model_prob: float = Field(..., gt=0.0, lt=1.0)
    market_prob: float = Field(..., gt=0.0, lt=1.0)
    outcome: Literal[0, 1]


class BrierSkillRequest(BaseModel):
    predictions: list[SettledPrediction] = Field(default_factory=list)
    min_settled: int = Field(50, ge=1, le=10000)
    max_ece: float = Field(0.10, gt=0.0, le=0.50)


def compute_brier_skill_metrics(
    predictions: list[dict[str, Any]],
    *,
    min_settled: int = 50,
    max_ece: float = 0.10,
) -> dict[str, Any]:
    """Compute Brier Score, Brier Skill vs market baseline, log loss & 10-bin ECE."""
    n = len(predictions)
    if n == 0:
        return {
            "n_settled": 0,
            "brier_model": None,
            "brier_market": None,
            "brier_skill_vs_market": None,
            "log_loss_model": None,
            "ece": None,
            "gate_passed": False,
            "status": "INSUFFICIENT_SAMPLE",
        }

    brier_m = 0.0
    brier_mkt = 0.0
    ll_m = 0.0
    bins: list[list[tuple[float, float]]] = [[] for _ in range(10)]
    for row in predictions:
        pm = max(1e-6, min(1.0 - 1e-6, float(row["model_prob"])))
        pk = max(1e-6, min(1.0 - 1e-6, float(row["market_prob"])))
        y = float(row["outcome"])
        brier_m += (pm - y) ** 2
        brier_mkt += (pk - y) ** 2
        ll_m += -(y * math.log(pm) + (1.0 - y) * math.log(1.0 - pm))
        idx = min(9, int(pm * 10.0))
        bins[idx].append((pm, y))

    brier_m /= n
    brier_mkt /= n
    ll_m /= n
    skill = (1.0 - (brier_m / brier_mkt)) if brier_mkt > 0 else 0.0
    ece = sum((len(b) / n) * abs(sum(p for p, _ in b) / len(b) - sum(y for _, y in b) / len(b)) for b in bins if b)

    passed = (n >= min_settled) and (skill > 0.0) and (ece <= max_ece)
    if n < min_settled:
        status = "INSUFFICIENT_SAMPLE"
    elif skill <= 0.0:
        status = "UNDERPERFORMS_MARKET"
    elif ece > max_ece:
        status = "POOR_CALIBRATION"
    else:
        status = "CALIBRATED_POSITIVE_SKILL"

    return {
        "n_settled": n,
        "brier_model": round(brier_m, 5),
        "brier_market": round(brier_mkt, 5),
        "brier_skill_vs_market": round(skill, 5),
        "log_loss_model": round(ll_m, 5),
        "ece": round(ece, 5),
        "gate_passed": passed,
        "status": status,
    }


@router.post("/analytics/brier-skill")
async def post_brier_skill(req: BrierSkillRequest) -> dict[str, Any]:
    """Compute V61-style Brier Skill vs market & ECE calibration error on settled predictions."""
    res = compute_brier_skill_metrics(
        [p.model_dump() for p in req.predictions],
        min_settled=req.min_settled,
        max_ece=req.max_ece,
    )
    return {"ok": True, **res, "timestamp": int(time.time())}
