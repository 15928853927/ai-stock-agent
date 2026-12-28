"""P4 测试：因子接入选股、市值锚定混合、样本外验证核心函数、TTM 净利润与实盘因子取数。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data import research_db  # noqa: E402
from src.factor import library, live, walkforward as wf  # noqa: E402


def _sample_financials() -> pd.DataFrame:
    rows = [
        {"code": "sh600001", "report_date": "2023-09-30", "announce_date": "2023-10-28",
         "name": "测试A", "eps": 0.7, "net_profit_cum": 70.0, "bps": 4.9},
        {"code": "sh600001", "report_date": "2023-12-31", "announce_date": "2024-04-25",
         "name": "测试A", "eps": 1.0, "net_profit_cum": 100.0, "bps": 5.5},
        {"code": "sh600001", "report_date": "2024-09-30", "announce_date": "2024-10-28",
         "name": "测试A", "eps": 0.8, "net_profit_cum": 80.0, "bps": 5.8},
    ]
    return pd.DataFrame(rows)


class TestWindowProfitTTM(unittest.TestCase):
    def test_net_profit_and_eps_ttm(self):
        fin = _sample_financials()
        snap = library.financial_snapshot_asof(fin, "2024-10-28")
        row = snap.loc["sh600001"]
        self.assertAlmostEqual(row["eps_ttm"], 0.8 + 1.0 - 0.7, places=6)
        self.assertAlmostEqual(row["net_profit_ttm"], 80.0 + 100.0 - 70.0, places=6)
        # 公告前不可见 2024Q3
        snap_prev = library.financial_snapshot_asof(fin, "2024-10-27")
        row_prev = snap_prev.loc["sh600001"]
        self.assertAlmostEqual(row_prev["eps_ttm"], 1.0, places=6)
        self.assertAlmostEqual(row_prev["net_profit_ttm"], 100.0, places=6)

    def test_missing_prior_period_not_fabricated(self):
        fin = _sample_financials().iloc[[2]].copy()  # 仅 2024Q3, 无上年同期
        snap = library.financial_snapshot_asof(fin, "2024-10-28")
        self.assertTrue(pd.isna(snap.loc["sh600001", "eps_ttm"]))
        self.assertTrue(pd.isna(snap.loc["sh600001", "net_profit_ttm"]))


class TestCompositeScore(unittest.TestCase):
    def test_direction_and_partial_coverage(self):
        codes = ["a", "b", "c", "d"]
        vals = {
            "bp": pd.Series([1.0, 2.0, 3.0, 4.0], index=codes),
            "low_vol": pd.Series([0.4, 0.3, 0.2, 0.1], index=codes),
        }
        weights = {"bp": 0.5, "low_vol": 0.5}
        df = live.compute_composite_scores(vals, codes, weights, min_weight_coverage=0.5)
        self.assertAlmostEqual(df.loc["d", "composite"], 1.0, places=6)
        self.assertAlmostEqual(df.loc["a", "composite"], 0.0, places=6)
        self.assertTrue(df["composite"].is_monotonic_increasing)
        # b 缺一个因子: 覆盖权重 0.5
        vals2 = {
            "bp": pd.Series([1.0, np.nan, 3.0, 4.0], index=codes),
            "low_vol": pd.Series([0.4, 0.3, 0.2, 0.1], index=codes),
        }
        df2 = live.compute_composite_scores(vals2, codes, weights, min_weight_coverage=0.5)
        self.assertFalse(pd.isna(df2.loc["b", "composite"]))
        df3 = live.compute_composite_scores(vals2, codes, weights, min_weight_coverage=0.6)
        self.assertTrue(pd.isna(df3.loc["b", "composite"]))

    def test_score_candidates_with_asof_temp_db(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            tdx = tmp / "tdx.db"
            conn = sqlite3.connect(tdx)
            conn.execute("CREATE TABLE daily_adj (code TEXT, trade_date TEXT, close REAL, volume REAL, amount REAL)")
            dates = pd.bdate_range("2023-06-01", periods=260)
            t = np.arange(len(dates), dtype=float)
            data = {
                "sh600001": 10 * (1 + 0.0005 * t) + 0.01 * np.sin(t),      # 低波动
                "sh600002": 10 * (1 + 0.08 * np.sin(t / 4)),               # 高波动
                "sh600003": 10 * (1 - 0.0002 * t),
            }
            rows = []
            for i, d in enumerate(dates):
                ds = d.strftime("%Y-%m-%d")
                for code, series in data.items():
                    px = float(series[i])
                    rows.append((code, ds, px, 100000.0 + i, px * (100000.0 + i)))
            conn.executemany("INSERT INTO daily_adj VALUES (?,?,?,?,?)", rows)
            conn.commit(); conn.close()

            rdb = tmp / "research.db"
            rc = research_db.connect(rdb)
            research_db.upsert_financials(rc, [
                {"code": c, "report_date": "2023-12-31", "announce_date": "2024-04-25",
                 "name": f"测试{c[-1]}", "eps": 1.0, "net_profit_cum": 100.0,
                 "bps": bps, "source": "test", "fetched_at": "2024-04-25T00:00:00"}
                for c, bps in (("sh600001", 15.0), ("sh600002", 5.0), ("sh600003", 8.0))
            ])
            rc.close()

            codes = list(data)
            w = {"low_vol": 0.5, "bp": 0.5}
            res = live.score_candidates(codes, as_of=dates[-1].strftime("%Y-%m-%d"),
                                        weights=w, tdx_db=tdx, research_db_path=rdb)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["coverage"], 1.0)
            comps = {c: res["scores"][c]["composite"] for c in codes}
            self.assertEqual(max(comps, key=comps.get), "sh600001")
            # 公告日前不可见该期财报, bp 不应出现在成分中
            res_early = live.score_candidates(codes, as_of="2024-03-01",
                                              weights=w, tdx_db=tdx, research_db_path=rdb,
                                              min_weight_coverage=0.4)
            self.assertEqual(res_early["status"], "ok")
            for c in codes:
                self.assertNotIn("bp", res_early["scores"][c]["components"])
                self.assertIn("low_vol", res_early["scores"][c]["components"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestSelectWithFactorModel(unittest.TestCase):
    def setUp(self):
        self.cands = [
            {"code": f"c{i}", "market_cap": float(i * 100), "name": f"N{i}"}
            for i in range(1, 6)
        ]
        self.cfg = {"enabled": True, "pool_multiplier": 2, "size_anchor": 0.0,
                    "min_coverage_ratio": 0.6, "min_weight_coverage": 0.5,
                    "weights": {"bp": 1.0}}
        self._orig_score = live.score_candidates

    def tearDown(self):
        live.score_candidates = self._orig_score

    def _fake_scores(self, mapping: dict, coverage: float = 1.0,
                     status: str = "ok") -> dict:
        scores = {k: {"composite": v, "weight_coverage": 1.0,
                      "components": {"bp": v}} for k, v in mapping.items()}
        return {"status": status, "as_of": "2026-12-25", "scores": scores,
                "scored_count": len(scores), "requested_count": len(mapping),
                "coverage": coverage, "weights": {"bp": 1.0}, "warnings": []}

    def test_pure_factor_and_anchor(self):
        mapping = {"c1": 0.1, "c2": 0.2, "c3": 0.9, "c4": 0.8}
        live.score_candidates = lambda codes, **kw: self._fake_scores(mapping)
        res = live.select_with_factor_model(self.cands, self.cfg, top_n=2)
        self.assertEqual([p["code"] for p in res["picked"]], ["c3", "c4"])
        self.assertEqual(res["meta"]["status"], "applied")
        self.assertEqual(res["meta"]["changed_vs_baseline"], 2)
        p = res["picked"][0]
        self.assertEqual(p["factor_score"], 0.9)
        self.assertIn("selection_score", p)
        # 纯市值锚定 = 基线
        cfg = dict(self.cfg, size_anchor=1.0)
        res2 = live.select_with_factor_model(self.cands, cfg, top_n=2)
        self.assertEqual([p["code"] for p in res2["picked"]], ["c1", "c2"])
        # 50/50 混合: c3 0.45+0.25=0.70; c1 0.05+0.50=0.55 领先
        cfg2 = dict(self.cfg, size_anchor=0.5)
        res3 = live.select_with_factor_model(self.cands, cfg2, top_n=2)
        self.assertEqual([p["code"] for p in res3["picked"]], ["c3", "c1"])

    def test_fallback_paths(self):
        called = []
        live.score_candidates = lambda codes, **kw: called.append(codes) or self._fake_scores({})
        res = live.select_with_factor_model(self.cands, dict(self.cfg, enabled=False), top_n=2)
        self.assertEqual(res["meta"]["status"], "disabled")
        self.assertEqual([p["code"] for p in res["picked"]], ["c1", "c2"])
        self.assertFalse(called)
        # 覆盖不足
        live.score_candidates = lambda codes, **kw: self._fake_scores({"c1": 0.5}, coverage=0.2)
        res2 = live.select_with_factor_model(self.cands, self.cfg, top_n=2)
        self.assertEqual(res2["meta"]["status"], "fallback_low_coverage")
        self.assertEqual([p["code"] for p in res2["picked"]], ["c1", "c2"])
        # 无因子数据
        live.score_candidates = lambda codes, **kw: self._fake_scores({}, coverage=0.0, status="no_factors")
        res3 = live.select_with_factor_model(self.cands, self.cfg, top_n=2)
        self.assertEqual(res3["meta"]["status"], "fallback_no_factor_data")
        # 候选数不足
        res4 = live.select_with_factor_model(self.cands[:2], self.cfg, top_n=2)
        self.assertEqual(res4["meta"]["status"], "insufficient_candidates")

    def test_resolve_weights_precedence(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            m = tmp / "model.json"
            m.write_text(json.dumps({"weights": {"bp": 3, "low_vol": 1}, "model_type": "test",
                                     "fitted_on": {"train_end": "2026-11-19"}}), encoding="utf-8")
            w, meta = live.resolve_weights({"weights": None}, model_path=m)
            self.assertAlmostEqual(w["bp"], 0.75)
            self.assertEqual(meta["source"], "model.json")
            w2, meta2 = live.resolve_weights({"weights": {"amihud": 2}}, model_path=m)
            self.assertEqual(set(w2), {"amihud"})
            self.assertEqual(meta2["source"], "rules")
            w3, _ = live.resolve_weights({}, model_path=tmp / "missing.json")
            self.assertIn("low_vol", w3)
            self.assertIn("bp", w3)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestWalkforwardCore(unittest.TestCase):
    def test_build_windows(self):
        wins = wf.build_windows(60, 24, 6, 6)
        self.assertEqual(len(wins), 6)
        self.assertEqual(wins[0], (0, 24, 24, 30))
        self.assertEqual(wins[-1], (30, 54, 54, 60))
        for a, b in zip(wins, wins[1:]):
            self.assertEqual(a[3], b[2])  # 样本外不重叠且连续
        with self.assertRaises(ValueError):
            wf.build_windows(60, 0, 6, 6)

    def test_period_scores_and_select_with_anchor(self):
        codes = ["a", "b", "c", "d"]
        panels = {
            "bp": pd.DataFrame([[1.0, 2.0, 3.0, 4.0]], index=["d1"], columns=codes),
            "low_vol": pd.DataFrame([[0.4, 0.3, 0.2, 0.1]], index=["d1"], columns=codes),
        }
        priors = {"bp": 1, "low_vol": -1}
        s = wf.compute_period_scores(panels, {"bp": 0.5, "low_vol": 0.5}, "d1", codes, priors)
        self.assertAlmostEqual(float(s["d"]), 1.0)
        self.assertAlmostEqual(float(s["a"]), 0.0)
        mc = pd.Series({"a": 100.0, "b": 200.0, "c": 300.0, "d": 400.0})
        self.assertEqual(wf.select_picks(s, mc, codes, 2, size_anchor=0.0), ["d", "c"])
        # d: 0.5*1+0.5*0.25=0.625; c: 0.5*(2/3)+0.5*0.5≈0.583 > b 0.542 > a 0.5
        self.assertEqual(wf.select_picks(s, mc, codes, 2, size_anchor=0.5), ["d", "c"])
        self.assertEqual(wf.select_picks(s, mc, codes, 2, size_anchor=1.0), ["a", "b"])

    def test_train_weights_ic_gating_and_fallback(self):
        codes = [f"s{i}" for i in range(40)]
        rng = np.random.default_rng(42)
        vals = rng.normal(size=40)
        panels = {
            "good": pd.DataFrame([vals], index=["d1"], columns=codes),
            "wrong": pd.DataFrame([vals], index=["d1"], columns=codes),
        }
        fwd = pd.DataFrame([0.01 * vals + rng.normal(scale=0.001, size=40)],
                           index=["d1"], columns=codes)
        elig = pd.DataFrame([[True] * 40], index=["d1"], columns=codes)
        w, detail = wf.compute_train_weights(
            panels, {"good": 1, "wrong": -1}, ["d1"], elig, fwd, min_stocks=10)
        self.assertAlmostEqual(w.get("good", 0.0), 1.0, places=6)
        self.assertEqual(w.get("wrong", 0.0), 0.0)
        self.assertGreater(detail["good"]["mean_ic"], 0.5)
        self.assertLess(detail["wrong"]["oriented_ic"], 0)
        # 全部不满足先验 -> 等权兜底
        w2, _ = wf.compute_train_weights(
            panels, {"wrong": -1}, ["d1"], elig, fwd, min_stocks=10)
        self.assertAlmostEqual(w2.get("wrong", 0.0), 1.0)
        w3, _ = wf.compute_train_weights(
            panels, {"wrong": -1}, ["d1"], elig, fwd, min_stocks=10, fallback_equal=False)
        self.assertEqual(w3, {})

    def test_summarize_returns(self):
        s = wf.summarize_returns([0.01, 0.01, 0.01], [0.01, 0.01, 0.01], periods_per_year=12)
        self.assertEqual(s["n_periods"], 3)
        self.assertAlmostEqual(s["net"]["cumulative_return"], 1.01 ** 3 - 1, places=5)
        self.assertAlmostEqual(s["net"]["max_drawdown"], 0.0, places=6)
        s2 = wf.summarize_returns([0.1, -0.2, 0.1], [0.1, -0.2, 0.1], periods_per_year=12)
        self.assertAlmostEqual(s2["net"]["max_drawdown"], -0.2, places=6)
        self.assertEqual(wf.summarize_returns([], [], 12), {"n_periods": 0})


if __name__ == "__main__":
    unittest.main()
