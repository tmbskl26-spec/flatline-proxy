"""Unit tests for FlatLine Pro unified fee engine, strict fill sim, and paper runner gate."""

from __future__ import annotations

import asyncio
import os
import sys
import typing
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Production Docker/CI runs Python 3.12, where `X | Y` works natively in FastAPI.
# When running tests locally on Python 3.9, shim eval_type_backport so route imports succeed.
if sys.version_info < (3, 10):
    import types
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

import backtester_v8_7
import fee_engine
import game_dip_sim_v9_3
import hedge_ev_v9_4
import ops_v9_0
import paper_runner
import v9_16_mm_desk
import v9_9_edges


class TestFeeEngine(unittest.TestCase):
    def test_kalshi_maker_series_policy(self) -> None:
        self.assertFalse(fee_engine.infer_series_maker_fee("KXBTCD"))
        self.assertFalse(fee_engine.infer_series_maker_fee("KXETHD-26DEC25-T3000"))
        self.assertFalse(fee_engine.infer_series_maker_fee("KXSOLD"))
        self.assertFalse(fee_engine.infer_series_maker_fee("KXNCAAWBGAME"))
        self.assertTrue(fee_engine.infer_series_maker_fee("KXNBAGAME"))
        self.assertTrue(fee_engine.infer_series_maker_fee("KXNBAGAME-26DEC25DENGSW-GSW"))
        self.assertTrue(fee_engine.infer_series_maker_fee("KXNFLGAME"))
        self.assertTrue(fee_engine.infer_series_maker_fee("KXNHLGAME"))
        self.assertTrue(fee_engine.infer_series_maker_fee("KXNBAPTS"))
        self.assertTrue(fee_engine.infer_series_maker_fee("KXEPLGAME"))

    def test_kalshi_fee_formulas(self) -> None:
        # 100 contracts at 50c => p*(1-p)=0.25
        # Taker: ceil(0.07 * 100 * 0.25 * 100) / 100 = 1.75
        self.assertEqual(fee_engine.kalshi_taker_fee_usd(100, 0.50), 1.75)
        # Maker on maker-fee series: 0.0175 * 100 * 0.25 = 0.4375
        self.assertAlmostEqual(fee_engine.kalshi_maker_fee_usd(100, 0.50, has_maker_fee=True), 0.4375, places=6)
        # Maker on $0 maker-fee series: 0.0
        self.assertEqual(fee_engine.kalshi_maker_fee_usd(100, 0.50, has_maker_fee=False), 0.0)
        # Series multiplier scales proportionally
        self.assertAlmostEqual(fee_engine.kalshi_maker_fee_usd(100, 0.50, fee_multiplier=2.0, has_maker_fee=True), 0.875, places=6)

    def test_pm_us_rebate_expiry_and_override(self) -> None:
        before = datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc)
        after = datetime(2027, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PM_US_REBATE_ACTIVE", None)
            active_b, _ = fee_engine.get_pm_us_rebate_status(before)
            active_a, _ = fee_engine.get_pm_us_rebate_status(after)
            self.assertTrue(active_b)
            self.assertFalse(active_a)
            fee_b = fee_engine.pm_us_taker_fee_usd(100, 0.50, now_utc=before)
            fee_a = fee_engine.pm_us_taker_fee_usd(100, 0.50, now_utc=after)
            self.assertAlmostEqual(fee_b, round(0.0695 * 25 * 0.30, 4), places=4)
            self.assertAlmostEqual(fee_a, round(0.0695 * 25, 4), places=4)
            self.assertGreater(fee_a, fee_b * 3.0)

        with patch.dict(os.environ, {"PM_US_REBATE_ACTIVE": "false"}):
            active, _ = fee_engine.get_pm_us_rebate_status(before)
            self.assertFalse(active)

    def test_pm_us_maker_override(self) -> None:
        with patch.dict(os.environ, {"PM_US_MAKER_FEE_MULT": "0.0"}):
            self.assertEqual(fee_engine.pm_us_maker_fee_usd(100, 0.50), 0.0)
        with patch.dict(os.environ, {"PM_US_MAKER_FEE_MULT": "0.01"}):
            self.assertAlmostEqual(fee_engine.pm_us_maker_fee_usd(100, 0.50), 0.25, places=6)


class TestHedgeAndBacktestFees(unittest.TestCase):
    def test_hedge_live_calc_accounts_for_sports_maker_fee(self) -> None:
        nba = asyncio.run(hedge_ev_v9_4.hedge_live_calc(
            entry_cents=50.0,
            stake_usd=50.0,
            current_yes_cents=65.0,
            venue="kalshi",
            fee_mode="maker",
            series="KXNBAGAME",
            fee_multiplier=1.0,
        ))
        btc = asyncio.run(hedge_ev_v9_4.hedge_live_calc(
            entry_cents=50.0,
            stake_usd=50.0,
            current_yes_cents=65.0,
            venue="kalshi",
            fee_mode="maker",
            series="KXBTCD",
            fee_multiplier=1.0,
        ))
        self.assertGreater(nba["position"]["entry_fee_usd"], 0.0)
        self.assertEqual(btc["position"]["entry_fee_usd"], 0.0)
        nba_lock = nba["strategies"][1]["pnl_if_win_usd"]
        btc_lock = btc["strategies"][1]["pnl_if_win_usd"]
        self.assertLess(nba_lock, btc_lock)

    def test_eval_strategies_charges_sl_taker_fee(self) -> None:
        # Enters at 50c, drops to 38c (hits SL of 12c)
        path = [50.0, 48.0, 38.0, 30.0]
        r_taker_sl = hedge_ev_v9_4._eval_strategies_on_path(
            path, False, 50.0, 50.0, 10.0, 12.0, "kalshi", "maker", None,
            has_maker_fee=False, stop_loss_is_taker=True,
        )
        r_maker_sl = hedge_ev_v9_4._eval_strategies_on_path(
            path, False, 50.0, 50.0, 10.0, 12.0, "kalshi", "maker", None,
            has_maker_fee=False, stop_loss_is_taker=False,
        )
        self.assertLess(r_taker_sl["stop_loss"], r_maker_sl["stop_loss"])

    def test_prop_backtester_nba_maker_fee_nonzero(self) -> None:
        self.assertGreater(backtester_v8_7._kalshi_fee_usd(100, 0.50, "maker", sport="nba"), 0.0)
        self.assertGreater(backtester_v8_7._kalshi_fee_usd(100, 0.50, "maker", sport="nhl"), 0.0)
        self.assertEqual(backtester_v8_7._kalshi_fee_usd(100, 0.50, "maker", sport=None), 0.0)

    def test_simulate_hedge_strategies_series_fee_diff(self) -> None:
        nba = asyncio.run(hedge_ev_v9_4.simulate_hedge_strategies(
            pregame_cents=55.0, entry_mode="dip", dip_cents=8.0, hedge_trigger_cents=8.0,
            sl_cents=10.0, stake_usd=50.0, venue="kalshi", fee_mode="maker",
            series="KXNBAGAME", paths=200, vol_per_step=0.22, edge_cents=0.0, seed=42,
        ))
        btc = asyncio.run(hedge_ev_v9_4.simulate_hedge_strategies(
            pregame_cents=55.0, entry_mode="dip", dip_cents=8.0, hedge_trigger_cents=8.0,
            sl_cents=10.0, stake_usd=50.0, venue="kalshi", fee_mode="maker",
            series="KXBTCD", paths=200, vol_per_step=0.22, edge_cents=0.0, seed=42,
        ))
        nba_eq = next(s for s in nba["strategies"] if s["key"] == "equal_lock")["net_pnl_usd"]
        btc_eq = next(s for s in btc["strategies"] if s["key"] == "equal_lock")["net_pnl_usd"]
        self.assertLess(nba_eq, btc_eq)


class TestGameDipStrictFill(unittest.TestCase):
    @staticmethod
    def _make_candles(prices: list[tuple[float, float, float, float]]) -> list[dict]:
        out = []
        for idx, (mid, hi, lo, ask_lo) in enumerate(prices):
            out.append({
                "end_period_ts": 1700000000 + idx * 60,
                "price": {"close_dollars": round(mid / 100.0, 4)},
                "yes_bid": {"high_dollars": round(hi / 100.0, 4), "low_dollars": round(lo / 100.0, 4)},
                "yes_ask": {"low_dollars": round(ask_lo / 100.0, 4)},
            })
        return out

    def test_exact_touch_rejected_in_strict_mode_filled_in_touch_mode(self) -> None:
        # Open 60c, dip 10c -> trigger 50c. Low hits EXACTLY 50c, then rebounds to 62c.
        seq = [(60, 61, 59, 60)] * 10 + [(51, 52, 50, 51)] + [(62, 63, 60, 62)] * 10
        candles = self._make_candles(seq)
        strict_res = game_dip_sim_v9_3._replay_one_game(
            candles, "yes", 10.0, 8.0, 10.0, 25.0, "maker", 35.0, 85.0,
            fill_model="strict", has_maker_fee=True,
        )
        touch_res = game_dip_sim_v9_3._replay_one_game(
            candles, "yes", 10.0, 8.0, 10.0, 25.0, "maker", 35.0, 85.0,
            fill_model="touch", has_maker_fee=True,
        )
        self.assertIsNotNone(strict_res)
        self.assertIsNotNone(touch_res)
        self.assertFalse(strict_res["filled"])
        self.assertTrue(touch_res["filled"])
        self.assertGreater(touch_res["fees_usd"], 0.0)

    def test_trade_through_fills_and_charges_sl_taker_fee(self) -> None:
        # Open 60c, trigger 50c. Bar dips to 49c (strict fill), then drops to 39c (SL at 40c).
        seq = [(60, 61, 59, 60)] * 10 + [(50, 51, 49, 50)] + [(39, 41, 38, 39)] * 10
        candles = self._make_candles(seq)
        rep = game_dip_sim_v9_3._replay_one_game(
            candles, "no", 10.0, 8.0, 10.0, 50.0, "maker", 35.0, 85.0,
            fill_model="strict", has_maker_fee=True,
        )
        self.assertIsNotNone(rep)
        self.assertTrue(rep["filled"])
        self.assertEqual(rep["exit_reason"], "STOP_LOSS")
        # Fee includes maker entry (~$0.44 on 100 ctr at 50c) + taker SL (~$1.68 on 100 ctr at 40c)
        self.assertGreater(rep["fees_usd"], 2.0)

    def test_simulate_game_dip_reflects_maker_fee(self) -> None:
        nba = asyncio.run(game_dip_sim_v9_3.simulate_game_dip(
            pregame_cents=58.0, dip_cents=10.0, tp_cents=8.0, sl_cents=10.0,
            stake_usd=50.0, fee_mode="maker", series="KXNBAGAME", paths=200, vol_per_step=0.22, seed=7,
        ))
        btc = asyncio.run(game_dip_sim_v9_3.simulate_game_dip(
            pregame_cents=58.0, dip_cents=10.0, tp_cents=8.0, sl_cents=10.0,
            stake_usd=50.0, fee_mode="maker", series="KXBTCD", paths=200, vol_per_step=0.22, seed=7,
        ))
        self.assertLess(nba["summary"]["ev_per_fill_maker_usd"], btc["summary"]["ev_per_fill_maker_usd"])


class TestMmStrictTickAndOps(unittest.TestCase):
    def setUp(self) -> None:
        v9_16_mm_desk._MM_QUOTES.clear()
        v9_16_mm_desk._MM_POSITIONS.clear()
        v9_16_mm_desk._MM_FILLS.clear()
        v9_16_mm_desk._MM_SEEN_TRADES.clear()

    def tearDown(self) -> None:
        v9_16_mm_desk._MM_QUOTES.clear()
        v9_16_mm_desk._MM_POSITIONS.clear()
        v9_16_mm_desk._MM_FILLS.clear()
        v9_16_mm_desk._MM_SEEN_TRADES.clear()

    def _seed_quote(self, tk: str = "KXBTCD-TEST") -> None:
        v9_16_mm_desk._MM_QUOTES[tk] = {
            "ticker": tk,
            "series": "KXBTCD",
            "title": "Test",
            "size": 10.0,
            "half_spread_cents": 3.0,
            "max_inventory": 25.0,
            "skew_per_contract_cents": 0.25,
            "fee_multiplier": 1.0,
            "has_maker_fee": False,
            "quoted_at_ts": 1700000000,
            "last_tick_ts": 1700000000,
            "ofi": 0.0,
            "ats_ratio": 1.0,
            "toxicity_status": "SAFE",
            "quote": {
                "anchor_cents": 50.0,
                "yes_bid_cents": 47.0,
                "yes_ask_cents": 53.0,
                "no_bid_cents": 47.0,
                "quote_yes_enabled": True,
                "quote_no_enabled": True,
                "net_pair_spread_cents": 6.0,
            },
        }

    def test_mm_tick_strict_vs_touch(self) -> None:
        tk = "KXBTCD-TEST"
        self._seed_quote(tk)
        fake_live = {
            "mid_cents": 50.0,
            "microprice_cents": 50.0,
            "ofi": 0.0,
            "ats": {"ats_ratio": 1.0},
            "toxicity_status": "SAFE",
            "trades": [
                {"trade_id": "t-touch", "taker_side": "no", "yes_price_dollars": 0.47, "count_fp": 8.0},
                {"trade_id": "t-through", "taker_side": "no", "yes_price_dollars": 0.46, "count_fp": 8.0},
            ],
        }
        with patch.object(v9_16_mm_desk, "_fetch_live_book_and_flow", new=AsyncMock(return_value=fake_live)), \
             patch.object(v9_16_mm_desk, "_save_mm_state"):
            res_strict = asyncio.run(v9_16_mm_desk.mm_paper_tick(ticker=tk, fill_model="strict", queue_haircut=0.5))
        self.assertEqual(res_strict["new_fills_count"], 1)
        self.assertEqual(res_strict["new_fills"][0]["trade_id"], "t-through")
        self.assertEqual(res_strict["new_fills"][0]["qty"], 4.0)  # 8.0 * 0.5 haircut
        self.assertEqual(res_strict["new_fills"][0]["fill_model"], "strict")

        # Now reset and verify touch mode fills both prints at full min(size, sz)
        self._seed_quote(tk)
        v9_16_mm_desk._MM_POSITIONS.clear()
        v9_16_mm_desk._MM_FILLS.clear()
        v9_16_mm_desk._MM_SEEN_TRADES.clear()
        with patch.object(v9_16_mm_desk, "_fetch_live_book_and_flow", new=AsyncMock(return_value=fake_live)), \
             patch.object(v9_16_mm_desk, "_save_mm_state"):
            res_touch = asyncio.run(v9_16_mm_desk.mm_paper_tick(ticker=tk, fill_model="touch", queue_haircut=0.5))
        self.assertEqual(res_touch["new_fills_count"], 2)
        self.assertEqual(res_touch["new_fills"][0]["qty"], 8.0)

    def test_ops_status_and_edges_client_pooling(self) -> None:
        st = asyncio.run(ops_v9_0.ops_status())
        self.assertIn("pm_us_rebate_days_left", st)
        self.assertIn("pm_us_maker_fee_mult", st)
        c1 = v9_9_edges._get_edges_client()
        c2 = v9_9_edges._get_edges_client()
        self.assertIs(c1, c2)


class TestPaperRunnerGoNoGo(unittest.TestCase):
    def test_hold_paper_with_rebate_warning(self) -> None:
        gate = paper_runner.evaluate_go_no_go(
            {"paired_round_trips": 0, "net_pnl_usd": 0.0, "avg_adverse_drift_cents": 0.0, "total_fills": 0},
            {"pm_us_rebate_active": True, "pm_us_rebate_days_left": 7.1, "mm_state_ephemeral_tmp": False, "mm_state_backend": "azure_blob"},
        )
        self.assertEqual(gate["status"], "HOLD_PAPER")
        self.assertFalse(gate["auto_live_enabled"])
        self.assertTrue(any("PM_US_REBATE_EXPIRY_WARNING" in w for w in gate["warnings"]))

    def test_ready_for_review_when_all_gates_pass(self) -> None:
        gate = paper_runner.evaluate_go_no_go(
            {"paired_round_trips": 125, "net_pnl_usd": 42.5, "avg_adverse_drift_cents": -0.3, "total_fills": 260},
            {"pm_us_rebate_active": False, "pm_us_rebate_days_left": 0.0, "mm_state_ephemeral_tmp": False, "mm_state_backend": "azure_blob"},
        )
        self.assertEqual(gate["status"], "READY_FOR_MICRO_LIVE_REVIEW")
        self.assertFalse(gate["auto_live_enabled"])
        self.assertTrue(any("PM_US_REBATE_EXPIRED" in w for w in gate["warnings"]))


if __name__ == "__main__":
    unittest.main()
