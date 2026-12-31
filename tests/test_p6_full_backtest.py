"""
test_p6_full_backtest.py — P6 真实历史完整回测、影子台账与产物口径测试

覆盖:
  - 回测权重读取 config/rules.json 且权重和为 1
  - conclusion_validity 判定(full / partial / invalid)
  - 期指规则选合约(远月/近月/主力)、合约月序列与到期日、基差历史分位
  - 转债双低筛选(增强过滤/价格/溢价率/强赎/排序 top_n)
  - 小市值层由 walk-forward 持仓+收盘价构建日频净值且期末收益精确对齐
  - 组合引擎日频指标/贡献度/敏感性
  - 影子组合台账(初始化/净值更新/回撤/连续失败计数/当前权重)
  - 期指 evaluation 使用真实历史分位与动态 data_gaps
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.backtest import backtest as bt_mod  # noqa: E402
from src.backtest import futures_hist, layers  # noqa: E402
from src.backtest.layers import LayerNav  # noqa: E402
from src import main as app_main  # noqa: E402
from src import portfolio_tracker  # noqa: E402


class TestBacktestValidityAndWeights(unittest.TestCase):
    def test_weights_from_rules_sum_to_one(self):
        w = layers.target_weights_from_rules()
        self.assertEqual(set(w), {"small_cap", "convertible", "futures", "cash"})
        self.assertAlmostEqual(sum(w.values()), 1.0, places=6)
        self.assertAlmostEqual(w["small_cap"], 0.15, places=6)
        self.assertAlmostEqual(w["convertible"], 0.20, places=6)
        self.assertAlmostEqual(w["futures"], 0.30, places=6)
        self.assertAlmostEqual(w["cash"], 0.35, places=6)

    def test_validity_full_partial_invalid(self):
        all_real = {"small_cap": "real", "convertible": "real_rotation", "futures": "real"}
        bench = {"sh000300": "real", "sh000905": "real"}
        self.assertEqual(bt_mod.determine_validity(all_real, bench)[0], "full")
        partial = dict(all_real, futures="unavailable")
        self.assertEqual(bt_mod.determine_validity(partial, bench)[0], "partial")
        none_real = {"small_cap": "unavailable", "convertible": "unavailable", "futures": "unavailable"}
        self.assertEqual(bt_mod.determine_validity(none_real, bench)[0], "invalid")

    def test_report_schema_and_disclaimer(self):
        dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
        def mk(name, q, rets):
            nav = list(np.cumprod([1.0] + [1 + r for r in rets]))
            return LayerNav(layer_name=name, dates=dates, nav=[round(float(x), 6) for x in nav],
                            returns=[0.0] + list(rets), data_quality=q, source="test",
                            meta={"backtest_method": "synthetic", "limitations": ["测试限制"]})
        lays = {
            "small_cap": mk("small_cap", "real", [0.01, -0.01, 0.02]),
            "convertible": mk("convertible", "real_rotation", [0.002, 0.001, 0.0]),
            "futures": mk("futures", "real", [0.005, -0.003, 0.004]),
        }
        benches = {"sh000300": mk("sh000300", "real", [0.0, 0.001, 0.002])}
        cfg = bt_mod.BacktestConfig()
        bt = bt_mod.PortfolioBacktester(cfg)
        bt.layers = lays
        bt.benchmarks = benches
        for code, b in benches.items():
            bt.bench_return_series[code] = pd.Series(b.returns, index=b.dates)
        bt.run()
        metrics = bt.calc_metrics()
        sens = bt.sensitivity_analysis()
        self.assertIn("annual_return", metrics)
        self.assertIn("baseline", sens)
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "backtest_report.json"
            rep = bt_mod.generate_report(metrics, sens, lays, benches, out, config=cfg)
            self.assertEqual(rep["conclusion_validity"], "full")
            self.assertIn("disclaimer", rep)
            self.assertAlmostEqual(sum(rep["config"]["weights"].values()), 1.0, places=6)
            self.assertTrue(out.exists())


class TestFuturesHistoryAndRules(unittest.TestCase):
    def test_month_codes_and_expiry(self):
        codes = futures_hist.month_codes("2311", "2402")
        self.assertEqual(codes, ["2311", "2312", "2401", "2402"])
        self.assertEqual(futures_hist.third_friday(2024, 1).isoformat(), "2024-01-19")
        self.assertEqual(futures_hist.contract_expiry("IC2401"), "2024-01-19")

    def test_pick_contract_modes(self):
        avail = [("IC2401", "2024-01-19"), ("IC2406", "2024-06-21")]
        spot = 5000.0
        date = "2024-01-02"
        days = 17
        def px_for(ann):
            return spot * (1.0 - ann * days / 365.0)
        c, mode, ann = layers._pick_contract(
            avail, spot, pd.Series({"IC2401": px_for(0.10), "IC2406": px_for(0.12)}), 0.08, 0.04, date)
        self.assertEqual((c, mode), ("IC2406", "far"))
        self.assertAlmostEqual(ann, 0.10, places=4)
        c, mode, _ = layers._pick_contract(
            avail, spot, pd.Series({"IC2401": px_for(0.02), "IC2406": px_for(0.05)}), 0.08, 0.04, date)
        self.assertEqual((c, mode), ("IC2401", "near"))
        c, mode, _ = layers._pick_contract(
            avail, spot, pd.Series({"IC2401": px_for(0.06), "IC2406": px_for(0.09)}), 0.08, 0.04, date)
        self.assertEqual((c, mode), ("IC2401", "main"))

    def test_current_percentile_uses_history(self):
        rows = []
        for i, v in enumerate(np.linspace(0.02, 0.20, 100)):
            rows.append({"trade_date": f"2024-01-{i % 28 + 1:02d}", "kind": "IC",
                         "near_ann": float(v), "days_to_expiry": 10})
            rows.append({"trade_date": f"2024-01-{i % 28 + 1:02d}", "kind": "IM",
                         "near_ann": float(v), "days_to_expiry": 10})
        hist = pd.DataFrame(rows)
        pct = futures_hist.current_percentile(0.11, 0.11, hist=hist)
        self.assertIsNotNone(pct)
        self.assertGreater(pct["IC"]["percentile"], 0.4)
        self.assertLess(pct["IC"]["percentile"], 0.6)
        self.assertIn("hist_median", pct["IC"])


class TestConvertibleSelection(unittest.TestCase):
    def test_enhanced_filters_and_ranking(self):
        codes = ["000001", "000002", "000003", "000004", "000005", "000006"]
        price = pd.Series([110.0, 121.0, 105.0, 108.0, 112.0, 109.0], index=codes)
        prem = pd.Series([10.0, 5.0, 8.0, 21.0, 16.0, 6.0], index=codes)
        cv = pd.Series([100.0, 100.0, 100.0, 100.0, 160.0, 100.0], index=codes)
        snap = pd.DataFrame({
            "rating": ["AAA", "AAA", "A+", "AA", "AA", "AA+"],
            "issue_size_yi": [10.0, 10.0, 10.0, 10.0, 10.0, 1.0],
            "stock_name": ["甲", "乙", "丙", "丁", "戊", "己"],
        }, index=codes)
        rc = {"price_max": 120, "premium_rate_max": 0.20, "top_n": 10}
        picks = layers.select_convertible_picks(price, prem, cv, snap, rc)
        # 000002 价格超限, 000003 评级偏低, 000004 溢价超限, 000005 强赎风险, 000006 规模不足
        self.assertEqual(picks, ["000001"])

    def test_month_end_dates(self):
        cal = ["2024-01-29", "2024-01-30", "2024-01-31", "2024-02-01", "2024-02-29",
               "2024-03-01", "2024-03-29"]
        self.assertEqual(layers._month_end_dates(cal, cal[0], "2024-03-01"),
                         ["2024-01-31", "2024-02-29"])


class TestSmallCapLayerBuilder(unittest.TestCase):
    def test_daily_nav_matches_walkforward_period_returns(self):
        with tempfile.TemporaryDirectory() as td:
            tdx = Path(td) / "tdx.db"
            conn = sqlite3.connect(str(tdx))
            conn.execute("CREATE TABLE daily_adj (code TEXT, trade_date TEXT, close REAL)")
            dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"]
            prices = [10.0, 10.5, 10.8, 11.0, 11.5]
            conn.executemany("INSERT INTO daily_adj VALUES (?,?,?)",
                             [("sh600001", d, p) for d, p in zip(dates, prices)])
            conn.commit(); conn.close()
            wf = Path(td) / "wf.json"
            wf.write_text(json.dumps({
                "methodology": {"horizon_days": 2},
                "oos": {"period_records": [
                    {"date": "2024-01-02", "strategy_net": 0.10, "strategy_gross": 0.10,
                     "strategy_picks": ["sh600001"]},
                    {"date": "2024-01-05", "strategy_net": 0.05, "strategy_gross": 0.047,
                     "strategy_picks": ["sh600001"]},
                ]},
            }), encoding="utf-8")
            nav = layers.build_small_cap_nav(wf_path=wf, tdx_db=tdx)
            self.assertEqual(nav.data_quality, "real")
            self.assertEqual(nav.dates[0], "2024-01-02")
            self.assertAlmostEqual(nav.nav[0], 1.0, places=6)
            self.assertAlmostEqual(nav.nav[-1], 1.10 * 1.05, places=4)
            self.assertEqual(len(nav.returns), len(nav.dates))


class TestPortfolioTracker(unittest.TestCase):
    def _inputs(self, sc_px, cb_px=100.0, ic_px=5000.0):
        sc = {"universe_ref_trade_date": "2024-01-02",
              "passed": [{"code": "sh600001", "last": sc_px}]}
        cb = {"passed": [{"code": "123107", "price": cb_px}]}
        fb = {"contract_detail": {"IC": {"future_price": ic_px}, "IM": {"future_price": 5500.0}}}
        return sc, cb, fb

    def test_shadow_nav_drawdown_and_failures(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            hist = Path(td) / "run_history.jsonl"
            hist.write_text(
                json.dumps({"run_time": "2024-01-02T15:10:00", "trading_day": True}) + "\n" +
                json.dumps({"run_time": "2024-01-03T15:10:00", "trading_day": True, "fetch_failed": True}) + "\n" +
                json.dumps({"run_time": "2024-01-04T15:10:00", "trading_day": True, "fetch_failed": True}) + "\n",
                encoding="utf-8")
            r0 = portfolio_tracker.update_shadow_portfolio(
                *self._inputs(10.0), state_path=state, history_path=hist, trade_date="2024-01-02")
            self.assertEqual(r0["nav"], 1.0)
            self.assertEqual(r0["max_drawdown"], 0.0)
            self.assertEqual(r0["rebalance_failures"], 2)
            self.assertEqual(r0["current_weights"]["small_cap"], 0.15)
            self.assertAlmostEqual(sum(r0["current_weights"].values()), 1.0, places=4)

            r1 = portfolio_tracker.update_shadow_portfolio(
                *self._inputs(11.0), state_path=state, history_path=hist, trade_date="2024-01-03")
            self.assertGreater(r1["nav"], 1.0)
            self.assertEqual(r1["max_drawdown"], 0.0)

            r2 = portfolio_tracker.update_shadow_portfolio(
                *self._inputs(9.9), state_path=state, history_path=hist, trade_date="2024-01-04")
            self.assertLess(r2["max_drawdown"], 0.0)
            self.assertEqual(r2["shadow_days"], 3)

    def test_get_current_weights_manual_override(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            state.write_text(json.dumps({"manual_current_weights": {"small_cap": 0.12}}), encoding="utf-8")
            w = portfolio_tracker.get_current_weights(state_path=state)
            self.assertEqual(w["small_cap"], 0.12)
            self.assertEqual(w["convertible"], 0.20)
            self.assertEqual(w["cash"], 0.35)


class TestFuturesEvaluationDynamic(unittest.TestCase):
    def test_real_percentile_and_gaps(self):
        fb = {"IC_annualized": 0.095, "IM_annualized": 0.095, "basis_source": "realtime_sina",
              "suggested_contract": {"IC": "x", "IM": "y"}}
        pct = {
            "IC": {"percentile": 0.45, "current": 0.095, "hist_median": 0.099,
                   "history_days": 589, "history_start": "2024-01-02", "history_end": "2026-12-25"},
            "IM": {"percentile": 0.40, "current": 0.095, "hist_median": 0.12,
                   "history_days": 589, "history_start": "2024-01-02", "history_end": "2026-12-25"},
        }
        ev = app_main._build_futures_evaluation(
            fb, data_as_of="2026-12-28", backtest_quality="real", overall_validity="full",
            forward_days=8, percentile_info=pct)
        self.assertIn("历史", ev["basis_percentile"])
        self.assertIn("分位", ev["basis_percentile"])
        self.assertIn("中等或偏低", ev["basis_percentile"])
        self.assertFalse(any("模拟" in g for g in ev["data_gaps"]))
        self.assertTrue(any("589 个交易日" in g for g in ev["data_gaps"]))


if __name__ == "__main__":
    unittest.main()
