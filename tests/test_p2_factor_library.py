"""P2 因子库单元测试：因子计算、as-of 防前视、股票池、评估与成本扣减。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "scripts"))

from src.factor import evaluate, library  # noqa: E402
import factor_eval  # noqa: E402


def _fin_row(**kw) -> dict:
    row = {
        "code": "sh600001", "report_date": "2024-03-31", "announce_date": "2024-04-20",
        "name": "测试股份", "industry": "银行", "eps": 0.2, "bps": 5.0, "roe": 10.0,
        "revenue_yoy": 5.0, "net_profit_yoy": 8.0, "gross_margin": 30.0,
        "ocfps": 0.4, "net_profit_cum": 2e8, "revenue": 1e9, "source": "test",
        "fetched_at": "2024-04-21T00:00:00",
    }
    row.update(kw)
    return row


class TestFactorMeta(unittest.TestCase):
    def test_all_factors_meta(self):
        self.assertEqual(len(library.FACTOR_META), len(library.PRICE_FACTORS) + len(library.FUNDAMENTAL_FACTORS))
        for name, meta in library.FACTOR_META.items():
            self.assertIn(meta["category"], ("price", "fundamental"))
            self.assertIn(meta["prior"], ("positive", "negative", "unknown"))
            self.assertIsInstance(meta["lookback"], int)
            self.assertTrue(meta["desc"])
        self.assertIn("bp", library.FUNDAMENTAL_FACTORS)
        self.assertIn("mom_20", library.PRICE_FACTORS)


class TestPriceFactors(unittest.TestCase):
    def setUp(self):
        self.dates = [f"2024-{m:02d}-{d:02d}" for m in range(1, 7) for d in range(1, 23)][:130]
        n = len(self.dates)
        self.rise = 1.0 + 0.01 * np.arange(n)
        self.flat = np.ones(n)
        self.close = pd.DataFrame({"sh600001": self.rise, "sz000002": self.flat}, index=self.dates)
        self.volume = pd.DataFrame({"sh600001": 100.0, "sz000002": 100.0}, index=self.dates)
        self.amount = pd.DataFrame({"sh600001": 1e8, "sz000002": 1e8}, index=self.dates)

    def test_momentum_and_ret5(self):
        pos = [len(self.dates) - 1]
        out = library.compute_price_factor("ret_5", self.close, self.volume, self.amount, pos)
        self.assertEqual(list(out.index), [self.dates[-1]])
        exp = self.rise[-1] / self.rise[-6] - 1
        self.assertAlmostEqual(out.loc[self.dates[-1], "sh600001"], exp, places=6)
        self.assertAlmostEqual(out.loc[self.dates[-1], "sz000002"], 0.0, places=6)
        for name, w in [("mom_20", 20), ("mom_60", 60), ("mom_120", 120)]:
            out = library.compute_price_factor(name, self.close, self.volume, self.amount, pos)
            exp = self.rise[-1] / self.rise[-1 - w] - 1
            self.assertAlmostEqual(out.loc[self.dates[-1], "sh600001"], exp, places=6)

    def test_volatility(self):
        n = len(self.dates)
        prices = np.array([1.0 if i % 2 == 0 else 1.01 for i in range(n)])
        close = pd.DataFrame({"sh600001": prices}, index=self.dates)
        out = library.compute_price_factor(
            "vol_60", close, self.volume[["sh600001"]], self.amount[["sh600001"]], [n - 1])
        val = out.iloc[0, 0]
        self.assertTrue(np.isfinite(val) and val > 0)
        # 早期位置不足 40 个观测时为 NaN
        early = library.compute_price_factor(
            "vol_60", close, self.volume[["sh600001"]], self.amount[["sh600001"]], [10])
        self.assertTrue(np.isnan(early.iloc[0, 0]))

    def test_volume_ratio(self):
        v = np.full(30, 100.0)
        v[-5:] = 200.0
        vol = pd.DataFrame({"sh600001": v}, index=self.dates[:30])
        close = pd.DataFrame({"sh600001": np.ones(30)}, index=self.dates[:30])
        amt = pd.DataFrame({"sh600001": np.ones(30)}, index=self.dates[:30])
        out = library.compute_price_factor("volume_ratio", close, vol, amt, [29])
        self.assertAlmostEqual(out.iloc[0, 0], 200.0 / 125.0, places=6)

    def test_amihud(self):
        n = len(self.dates)
        prices = np.array([1.0 * (1.01 ** i) for i in range(n)])
        close = pd.DataFrame({"sh600001": prices}, index=self.dates)
        amt = pd.DataFrame({"sh600001": 1e8}, index=self.dates)
        vol = self.volume[["sh600001"]]
        out = library.compute_price_factor("amihud_60", close, vol, amt, [n - 1])
        val = out.iloc[0, 0]
        ret = prices[-1] / prices[-2] - 1
        self.assertAlmostEqual(val, ret / 1e8 * 1e9, places=3)
        # 成交额全 0 时无有效观测 -> NaN
        out_zero = library.compute_price_factor(
            "amihud_60", close, vol, pd.DataFrame({"sh600001": 0.0}, index=self.dates), [n - 1])
        self.assertTrue(np.isnan(out_zero.iloc[0, 0]))


class TestFinancialAsOf(unittest.TestCase):
    def setUp(self):
        self.fin = pd.DataFrame([
            _fin_row(report_date="2023-03-31", announce_date="2023-04-20", eps=0.2),
            _fin_row(report_date="2023-06-30", announce_date="2023-08-20", eps=0.5),
            _fin_row(report_date="2023-12-31", announce_date="2024-03-20", eps=1.0),
            _fin_row(report_date="2024-06-30", announce_date="2024-08-20", eps=0.6),
            _fin_row(code="sz000002", report_date="2023-12-31",
                     announce_date="2024-04-01", eps=1.0, name="平安银行"),
        ])

    def test_announce_gate_no_lookahead(self):
        snap = library.financial_snapshot_asof(self.fin, "2023-04-19")
        self.assertTrue(snap.empty)
        snap = library.financial_snapshot_asof(self.fin, "2023-04-20")
        self.assertEqual(snap.loc["sh600001", "report_date"], "2023-03-31")
        # 2024-03-19: 2023 年报(3-20 公告)尚不可见; 只能看到 2023H1
        snap = library.financial_snapshot_asof(self.fin, "2024-03-19")
        self.assertEqual(snap.loc["sh600001", "report_date"], "2023-06-30")
        self.assertNotIn("sz000002", snap.index)
        # 缺 2022 同期数据 -> TTM 无法推导, 为 NaN, 不补造
        self.assertTrue(np.isnan(snap.loc["sh600001", "eps_ttm"]))

    def test_ttm_derivation(self):
        snap = library.financial_snapshot_asof(self.fin, "2024-08-20")
        # A: Q2 累计 0.6 + 上年年报 1.0 - 上年 Q2 0.5 = 1.1
        self.assertAlmostEqual(snap.loc["sh600001", "eps_ttm"], 1.1, places=6)
        # B: 最新年报 Q4 直接用累计值
        self.assertAlmostEqual(snap.loc["sz000002", "eps_ttm"], 1.0, places=6)

    def test_latest_report_date_selected(self):
        snap = library.financial_snapshot_asof(self.fin, "2024-08-20")
        self.assertEqual(snap.loc["sh600001", "report_date"], "2024-06-30")
        # 2024-08-20 之前应仍为 2023 年报
        snap2 = library.financial_snapshot_asof(self.fin, "2024-08-19")
        self.assertEqual(snap2.loc["sh600001", "report_date"], "2023-12-31")

    def test_factor_values_and_st_flag(self):
        fin = pd.DataFrame([
            _fin_row(code="sh600001", report_date="2023-12-31", announce_date="2024-04-20",
                     bps=5.0, eps=1.0, roe=12.0, ocfps=0.8, name="*ST测试"),
            _fin_row(code="sz000002", report_date="2023-12-31", announce_date="2024-04-20",
                     bps=10.0, eps=1.0, roe=8.0, ocfps=0.5, name="平安银行"),
        ])
        close_row = pd.Series({"sh600001": 10.0, "sz000002": 20.0, "sz300001": 30.0})
        vals, is_st = library.financial_factor_values(fin, "2024-08-20", close_row)
        self.assertAlmostEqual(vals["bp"]["sh600001"], 0.5, places=6)
        self.assertAlmostEqual(vals["ep_ttm"]["sh600001"], 0.1, places=6)
        self.assertAlmostEqual(vals["ocf_quality"]["sh600001"], 0.16, places=6)
        self.assertTrue(is_st["sh600001"])
        self.assertFalse(is_st["sz000002"])
        self.assertTrue(np.isnan(vals["bp"]["sz300001"]))  # 无财务数据不臆测
        self.assertFalse(is_st["sz300001"])


class TestUniverseAndForward(unittest.TestCase):
    def setUp(self):
        self.codes = ["sh600001", "sh600002", "sz000002", "sz300001", "bj830001"]
        self.dates = ["2024-01-02", "2024-01-03", "2024-01-04"]
        data = {
            "sh600001": [10.0, 10.0, 11.0],   # 主板 +10% 涨停
            "sh600002": [10.0, 10.0, 10.0],   # 停牌(量=0)
            "sz000002": [10.0, 10.0, 10.5],   # ST 主板 +5% 涨停
            "sz300001": [10.0, 10.0, 11.5],   # 创业板 +15% 未涨停
            "bj830001": [10.0, 10.0, 13.0],   # 北交所, 默认剔除板块
        }
        self.close = pd.DataFrame(data, index=self.dates)
        vol = pd.DataFrame(100.0, index=self.dates, columns=self.codes)
        vol.loc[self.dates[2], "sh600002"] = 0.0
        self.volume = vol
        self.reb = [self.dates[2]]
        self.st = pd.DataFrame(
            [[False, False, True, False, False]], index=self.reb, columns=self.codes)

    def test_universe_filters(self):
        pos = [2]
        mask = library.build_universe_mask(
            self.close, self.volume, pos, self.reb, self.st, exclude_boards=("bse",))
        row = mask.loc[self.reb[0]]
        self.assertFalse(row["sh600001"], "涨停应剔除")
        self.assertFalse(row["sh600002"], "停牌应剔除")
        self.assertFalse(row["sz000002"], "ST 5% 涨停应剔除")
        self.assertTrue(row["sz300001"], "创业板 15% 未涨停应保留")
        self.assertFalse(row["bj830001"], "剔除 bse")
        # 不剔除板块时北交所 30% 涨停也应被剔除
        mask2 = library.build_universe_mask(
            self.close, self.volume, pos, self.reb, self.st, exclude_boards=())
        self.assertFalse(mask2.loc[self.reb[0], "bj830001"])

    def test_forward_returns(self):
        close = pd.DataFrame(
            {"A": [10.0, 11.0, 12.0, 13.2], "B": [5.0, np.nan, 6.0, 6.6]},
            index=["d1", "d2", "d3", "d4"])
        pos = [0, 2]
        fwd = library.forward_returns(close, pos, 1, ["d1", "d3"])
        self.assertAlmostEqual(fwd.loc["d1", "A"], 0.10, places=6)
        self.assertTrue(np.isnan(fwd.loc["d1", "B"]))
        self.assertAlmostEqual(fwd.loc["d3", "A"], 0.10, places=6)
        self.assertAlmostEqual(fwd.loc["d3", "B"], 0.10, places=6)
        # 末尾无法构造前瞻收益 -> NaN 行
        fwd2 = library.forward_returns(close, [3], 1, ["d4"])
        self.assertTrue(fwd2.isna().all().all())


class TestEvaluation(unittest.TestCase):
    def setUp(self):
        self.codes = [f"sh60{i:04d}" for i in range(50)]
        self.dates = ["2024-01-31", "2024-02-29", "2024-03-29"]
        rng = np.random.default_rng(7)
        base = rng.normal(0, 0.05, size=(3, 50))
        self.fwd = pd.DataFrame(base, index=self.dates, columns=self.codes)
        self.mask = pd.DataFrame(True, index=self.dates, columns=self.codes)

    def test_perfect_positive_factor(self):
        factor = self.fwd.copy()  # 与未来收益完全一致(仅用于验证评估逻辑)
        res = evaluate.evaluate_factor("mom_20", factor, self.fwd, self.mask,
                                       quantiles=5, cost_rate_by_date=0.002, min_stocks=30)
        self.assertEqual(res["n_periods"], 3)
        self.assertAlmostEqual(res["ic_mean"], 1.0, places=6)
        self.assertTrue(res["direction_hit"])
        self.assertGreater(res["quantile_mean_returns"]["Q5"], res["quantile_mean_returns"]["Q1"])
        self.assertGreater(res["long_short_mean"], 0)
        self.assertLess(res["top_quantile_mean_net"], res["top_quantile_mean"])
        self.assertLess(res["long_short_mean_net"], res["long_short_mean"])
        self.assertAlmostEqual(res["monotonicity"], 1.0, places=6)
        self.assertIn("样本期数不足", res["sample_note"])

    def test_perfect_negative_factor_and_prior(self):
        factor = -self.fwd.copy()
        res = evaluate.evaluate_factor("ret_5", factor, self.fwd, self.mask,
                                       quantiles=5, cost_rate_by_date=0.0, min_stocks=30)
        self.assertAlmostEqual(res["ic_mean"], -1.0, places=6)
        self.assertTrue(res["direction_hit"])  # ret_5 先验为负
        self.assertLess(res["long_short_mean"], 0)

    def test_constant_factor_and_insufficient_cross_section(self):
        const = pd.DataFrame(1.0, index=self.dates, columns=self.codes)
        res = evaluate.evaluate_factor("roe", const, self.fwd, self.mask, min_stocks=30)
        self.assertEqual(res["n_periods"], 0)
        self.assertIsNone(res["ic_mean"])
        small_mask = pd.DataFrame(False, index=self.dates, columns=self.codes)
        small_mask.iloc[0, :10] = True
        res2 = evaluate.evaluate_factor("roe", self.fwd, self.fwd, small_mask,
                                        min_stocks=30)
        self.assertEqual(res2["n_periods"], 0)

    def test_quantile_groups(self):
        vals = np.arange(10, dtype=float)
        g = evaluate.quantile_groups(vals, 5)
        self.assertEqual(g.min(), 0)
        self.assertEqual(g.max(), 4)
        self.assertEqual(int((g == 0).sum()), 2)
        self.assertTrue((g[:2] == 0).all() and (g[-2:] == 4).all())

    def test_rank_factors_sorted(self):
        r = {
            "a": {"ic_mean": 0.02, "category": "price", "prior": "positive", "ic_ir": 0.1, "ic_t": 0.2, "n_periods": 5},
            "b": {"ic_mean": -0.05, "category": "price", "prior": "negative", "ic_ir": -0.3, "ic_t": -0.6, "n_periods": 5},
        }
        ranking = evaluate.rank_factors(r)
        self.assertEqual([x["name"] for x in ranking], ["b", "a"])


class TestRebalanceHelpers(unittest.TestCase):
    def test_select_positions(self):
        dates = ["2022-01-03", "2022-01-04", "2022-01-05", "2022-01-06", "2022-01-07",
                 "2022-01-10", "2022-01-11", "2022-01-12", "2022-01-13", "2022-01-14"]
        pos = factor_eval.select_rebalance_positions(dates, "2022-01-05", "2022-01-14",
                                                     horizon=2, rebalance=3)
        self.assertEqual(pos, [2, 5])
        pos_end = factor_eval.select_rebalance_positions(dates, "2022-01-05", "2022-01-07",
                                                         horizon=2, rebalance=3)
        self.assertEqual(pos_end, [2])
        self.assertEqual(factor_eval.select_rebalance_positions(
            dates, "2023-01-01", "2023-12-31", 2, 3), [])

    def test_detect_last_full_date(self):
        close = pd.DataFrame(
            [[1, 1, 1, 1, 1], [1, 1, 1, 1, 1], [1, 1, 1, 1, 1], [1, np.nan, np.nan, np.nan, np.nan]],
            index=["2026-12-24", "2026-12-25", "2026-12-26", "2026-12-28"],
            columns=list("ABCDE"))
        self.assertEqual(factor_eval.detect_last_full_date(close), "2026-12-26")


if __name__ == "__main__":
    unittest.main()
