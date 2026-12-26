"""Unit tests for v9.32 Edgeforce-AI ports and MM auto-quote fallback."""

from __future__ import annotations

import asyncio
import sys
import types
import typing
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.version_info < (3, 10):
    _orig_eval_type = typing._eval_type

    def _py39_eval_type(t, globalns, localns, recursive_guard=frozenset()):
        if isinstance(t, typing.ForwardRef) and "|" in t.__forward_arg__:
            parts = [p.strip() for p in t.__forward_arg__.split("|")]
            mapped = [typing.Any if p == "None" else p for p in parts]
            if "None" in parts:
                non_none = [p for p in parts if p != "None"]
                expr = f"Optional[{non_none[0]}]" if len(non_none) == 1 else f"Optional[Union[{', '.join(non_none)}]]"
            else:
                expr = f"Union[{', '.join(mapped)}]"
            g = dict(globalns or {})
            g.setdefault("Optional", typing.Optional)
            g.setdefault("Union", typing.Union)
            t = typing.ForwardRef(expr)
            return _orig_eval_type(t, g, localns, recursive_guard)
        return _orig_eval_type(t, globalns, localns, recursive_guard)

    _shim = types.ModuleType("eval_type_backport")
    _shim.eval_type_backport = lambda value, globalns=None, localns=None, try_default=True: _py39_eval_type(value, globalns, localns)
    sys.modules.setdefault("eval_type_backport", _shim)
    typing._eval_type = _py39_eval_type

import edgeforce_ports
import ops_v9_0
import paper_runner
import v9_16_mm_desk


class TestThreeWaySoccerDipArb(unittest.TestCase):
    def test_complete_profitable_3way_set(self) -> None:
        res = edgeforce_ports.analyze_three_way_dip(
            [
                {"outcome": "home", "venue": "kalshi", "price": 0.40, "filled_contracts": 100, "fee_mode": "maker", "series": "KXBTCD"},
                {"outcome": "draw", "venue": "kalshi", "price": 0.25, "filled_contracts": 100, "fee_mode": "maker", "series": "KXBTCD"},
                {"outcome": "away", "venue": "kalshi", "price": 0.30, "filled_contracts": 100, "fee_mode": "maker", "series": "KXBTCD"},
            ],
            settlement_equivalent=True,
        )
        self.assertEqual(res["status"], "complete")
        self.assertTrue(res["guaranteed_profit"])
        self.assertAlmostEqual(res["worst_case_profit_usd"], 5.0, places=4)

    def test_sports_maker_fee_reduces_3way_profit(self) -> None:
        res = edgeforce_ports.analyze_three_way_dip(
            [
                {"outcome": "home", "venue": "kalshi", "price": 0.40, "filled_contracts": 100, "fee_mode": "maker", "series": "KXEPLGAME"},
                {"outcome": "draw", "venue": "kalshi", "price": 0.25, "filled_contracts": 100, "fee_mode": "maker", "series": "KXEPLGAME"},
                {"outcome": "away", "venue": "kalshi", "price": 0.30, "filled_contracts": 100, "fee_mode": "maker", "series": "KXEPLGAME"},
            ],
            settlement_equivalent=True,
        )
        self.assertGreater(res["fees_usd"], 0.0)
        self.assertLess(res["worst_case_profit_usd"], 5.0)

    def test_partial_exposure_and_settlement_mismatch(self) -> None:
        partial = edgeforce_ports.analyze_three_way_dip(
            [
                {"outcome": "home", "venue": "kalshi", "price": 0.40, "filled_contracts": 100, "fee_per_contract": 0.0},
                {"outcome": "draw", "venue": "kalshi", "price": 0.25, "filled_contracts": 50, "fee_per_contract": 0.0},
                {"outcome": "away", "venue": "kalshi", "price": 0.30, "filled_contracts": 100, "fee_per_contract": 0.0},
            ],
            settlement_equivalent=True,
        )
        self.assertEqual(partial["status"], "partial_exposure")
        self.assertFalse(partial["guaranteed_profit"])

        mismatch = edgeforce_ports.analyze_three_way_dip(
            [
                {"outcome": "home", "venue": "kalshi", "price": 0.40, "filled_contracts": 100, "fee_per_contract": 0.0},
                {"outcome": "draw", "venue": "kalshi", "price": 0.25, "filled_contracts": 100, "fee_per_contract": 0.0},
                {"outcome": "away", "venue": "polymarket_us", "price": 0.30, "filled_contracts": 100, "fee_per_contract": 0.0},
            ],
            settlement_equivalent=False,
        )
        self.assertEqual(mismatch["status"], "invalid")
        self.assertEqual(mismatch["reason"], "settlement_not_equivalent")


class TestStrictScalpPlanner(unittest.TestCase):
    def _base_req(self, **overrides):
        kwargs = dict(
            venue="kalshi",
            market_id="KXNBAGAME-TEST",
            series="KXNBAGAME",
            side="yes",
            fair_probability=0.58,
            best_bid=0.50,
            best_ask=0.54,
            buy_limit=0.50,
            buy_fee_mode="maker",
            sell_fee_mode="maker",
            owned_contracts=10,
            open_sell_contracts=2,
            confirmed_buy_fill_contracts=10,
            acquisition_fill_prices=[0.48, 0.52],
            minimum_net_profit_per_contract=0.02,
            minimum_entry_edge=0.03,
            max_spread=0.08,
            market_data_age_ms=500.0,
            max_data_age_ms=30000.0,
            market_open=True,
            trading_halted=False,
            kill_switch=False,
            model_validated=True,
        )
        kwargs.update(overrides)
        return edgeforce_ports.ScalpPlanRequest(**kwargs)

    def test_approved_uses_highest_cost_basis_and_real_fees(self) -> None:
        res = edgeforce_ports.plan_strict_scalp(self._base_req())
        self.assertEqual(res["status"], "paper_approved")
        self.assertEqual(res["basis_price"], 0.52)
        self.assertEqual(res["sell_quantity"], 8)  # 10 owned - 2 open sells
        self.assertGreater(res["buy_fee_per_contract"], 0.0)
        self.assertGreater(res["sell_fee_per_contract"], 0.0)
        self.assertGreaterEqual(res["exit_limit"], 0.55)

    def test_blocks_stale_kill_switch_and_uncalibrated(self) -> None:
        self.assertIn("stale_market_data", edgeforce_ports.plan_strict_scalp(self._base_req(market_data_age_ms=60000.0))["reasons"])
        self.assertIn("kill_switch_active", edgeforce_ports.plan_strict_scalp(self._base_req(kill_switch=True))["reasons"])
        self.assertIn("uncalibrated_model", edgeforce_ports.plan_strict_scalp(self._base_req(model_validated=False))["reasons"])
        self.assertIn("oversubscribed_inventory", edgeforce_ports.plan_strict_scalp(self._base_req(open_sell_contracts=12))["reasons"])


class TestBrierSkillAndGoNoGo(unittest.TestCase):
    def test_brier_skill_positive_vs_negative(self) -> None:
        # Well-calibrated sharp model (0.80 wins 80%, 0.20 wins 20%) beats flat 0.50 market
        good = (
            [{"model_prob": 0.80, "market_prob": 0.50, "outcome": 1}] * 32
            + [{"model_prob": 0.80, "market_prob": 0.50, "outcome": 0}] * 8
            + [{"model_prob": 0.20, "market_prob": 0.50, "outcome": 0}] * 8
            + [{"model_prob": 0.20, "market_prob": 0.50, "outcome": 1}] * 2
        )
        res_g = edgeforce_ports.compute_brier_skill_metrics(good, min_settled=50, max_ece=0.10)
        self.assertTrue(res_g["gate_passed"])
        self.assertGreater(res_g["brier_skill_vs_market"], 0.0)
        self.assertEqual(res_g["ece"], 0.0)
        self.assertEqual(res_g["status"], "CALIBRATED_POSITIVE_SKILL")

        bad = [{"model_prob": 0.85, "market_prob": 0.50, "outcome": 0}] * 30 + [
            {"model_prob": 0.15, "market_prob": 0.50, "outcome": 1}
        ] * 20
        res_b = edgeforce_ports.compute_brier_skill_metrics(bad, min_settled=50, max_ece=0.10)
        self.assertFalse(res_b["gate_passed"])
        self.assertEqual(res_b["status"], "UNDERPERFORMS_MARKET")

        # Integrated into paper_runner Go/No-Go gate
        gate = paper_runner.evaluate_go_no_go(
            {"paired_round_trips": 120, "net_pnl_usd": 15.0, "avg_adverse_drift_cents": -0.2, "total_fills": 250},
            {"pm_us_rebate_active": False, "pm_us_rebate_days_left": 0.0, "mm_state_ephemeral_tmp": False, "mm_state_backend": "azure_blob"},
            calibration=res_b,
        )
        self.assertEqual(gate["status"], "HOLD_PAPER")
        self.assertFalse(gate["checks"]["brier_skill_calibration"]["passed"])


class TestAutoQuoteFallbackAndVersion(unittest.TestCase):
    def test_auto_quote_falls_back_when_primary_empty(self) -> None:
        async def _fake_select(series, min_spread, **kwargs):
            if "KXBTCD" in series:
                return {"candidates": []}
            return {
                "candidates": [
                    {"ticker": "KXNHLGAME-TEST1", "spread_cents": 4.0, "toxicity_status": "SAFE", "score": 60.5},
                    {"ticker": "KXNHLGAME-TEST2", "spread_cents": 5.0, "toxicity_status": "SAFE", "score": 60.0},
                ]
            }

        async def _fake_quote(req):
            return {
                "execution_mode": "paper",
                "quote_entry": {
                    "has_maker_fee": True,
                    "quote": {"yes_bid_cents": 48.0, "no_bid_cents": 48.0, "net_pair_spread_cents": 2.3},
                },
            }

        req = v9_16_mm_desk.AutoQuoteRequest(
            series="KXBTCD,KXETHD",
            top_n=3,
            size=5.0,
            max_inventory=25.0,
            min_spread=2.0,
            fallback_series="KXNHLGAME,KXNBAGAME",
            fallback_min_spread=4.0,
        )
        with patch.object(v9_16_mm_desk, "mm_select_candidates", side_effect=_fake_select), \
             patch.object(v9_16_mm_desk, "mm_paper_quote", side_effect=_fake_quote):
            res = asyncio.run(v9_16_mm_desk.mm_paper_auto_quote(req))

        self.assertTrue(res["used_fallback"])
        self.assertEqual(res["safe_candidates_found"], 0)
        self.assertEqual(res["quoted_count"], 2)
        self.assertEqual(res["quoted"][0]["ticker"], "KXNHLGAME-TEST1")
        self.assertEqual(ops_v9_0.FLATLINE_VERSION, "v9.45")


if __name__ == "__main__":
    unittest.main()
