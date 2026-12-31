"""
test_p8_factor_optimization.py — 因子模型离线优化相关单测（严格离线，不访问网络）

覆盖:
  - live.FACTOR_SPECS 扩展（roe/gross_margin/ocf_quality）与 walk-forward 面板接线
  - 模型权重文件包含新因子时可正常读取/归一化
  - as-of 临时库端到端取数包含现金流质量因子
  - 晋升闸门：同一 OOS 窗口即使收益更高也不能当作第二个独立窗口（回归）
  - 离线实验辅助函数: 单因子上限水填充 / t 值门控权重 / 候选池掩码
"""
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
sys.path.insert(0, str(BASE_DIR / "scripts"))

import factor_optimize  # noqa: E402
import factor_walkforward as fw_script  # noqa: E402
from src.data import research_db  # noqa: E402
from src.factor import live, promotion  # noqa: E402


class TestFactorUniverseExtension(unittest.TestCase):
    def test_live_specs_and_walkforward_wiring(self):
        for key in ("roe", "gross_margin", "ocf_quality"):
            self.assertIn(key, live.FACTOR_SPECS)
            self.assertEqual(live.FACTOR_SPECS[key]["prior"], 1)
            self.assertIn(live.FACTOR_SPECS[key]["library_factor"], live.FUND_RAW)
        self.assertEqual(set(fw_script.PRIORS), set(live.FACTOR_SPECS))
        self.assertEqual(len(fw_script.PRIORS), 9)
        self.assertIn("ocf_quality", fw_script.FUND_RAW)
        self.assertEqual(fw_script.FUND_RAW["ocf_quality"], "ocf_quality")
        self.assertIn("amihud", fw_script.PRICE_RAW)

    def test_model_weights_with_new_factors_normalized(self):
        with tempfile.TemporaryDirectory() as td:
            m = Path(td) / "model.json"
            m.write_text(json.dumps({"weights": {
                "bp": 0.1, "ep_ttm": 0.1, "low_vol": 0.1, "reversal": 0.2,
                "volume_reversal": 0.1, "amihud": 0.1, "roe": 0.1,
                "gross_margin": 0.1, "ocf_quality": 0.1, "unknown": 0.5,
            }}), encoding="utf-8")
            w, meta = live.load_model_weights(m)
            self.assertNotIn("unknown", w)
            self.assertEqual(len(w), 9)
            self.assertAlmostEqual(sum(w.values()), 1.0, places=5)
            self.assertEqual(meta["source"], "model.json")

    def test_score_candidates_asof_includes_quality_factor(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            tdx = tmp / "tdx.db"
            conn = sqlite3.connect(tdx)
            conn.execute("CREATE TABLE daily_adj (code TEXT, trade_date TEXT, close REAL, volume REAL, amount REAL)")
            dates = pd.bdate_range("2024-01-02", periods=100)
            rows = []
            for i, d in enumerate(dates):
                ds = d.strftime("%Y-%m-%d")
                for code, px in (("sh600001", 10.0 + 0.01 * i), ("sh600002", 12.0 + 0.01 * i)):
                    rows.append((code, ds, px, 100000.0, px * 100000.0))
            conn.executemany("INSERT INTO daily_adj VALUES (?,?,?,?,?)", rows)
            conn.commit()
            conn.close()

            rdb = tmp / "research.db"
            rc = research_db.connect(rdb)
            research_db.upsert_financials(rc, [
                {"code": "sh600001", "report_date": "2023-12-31", "announce_date": "2024-04-25",
                 "name": "测试1", "eps": 1.0, "net_profit_cum": 100.0, "bps": 5.0,
                 "roe": 12.0, "gross_margin": 30.0, "ocfps": 0.8,
                 "source": "test", "fetched_at": "2024-04-25T00:00:00"},
                {"code": "sh600002", "report_date": "2023-12-31", "announce_date": "2024-04-25",
                 "name": "测试2", "eps": 1.0, "net_profit_cum": 100.0, "bps": 8.0,
                 "roe": 15.0, "gross_margin": 20.0, "ocfps": 2.0,
                 "source": "test", "fetched_at": "2024-04-25T00:00:00"},
            ])
            rc.close()

            codes = ["sh600001", "sh600002"]
            as_of = dates[-1].strftime("%Y-%m-%d")
            w = {"roe": 0.5, "ocf_quality": 0.5}
            res = live.score_candidates(codes, as_of=as_of, weights=w,
                                        tdx_db=tdx, research_db_path=rdb)
            self.assertEqual(res["status"], "ok")
            for c in codes:
                comps = res["scores"][c]["components"]
                self.assertIn("roe", comps)
                self.assertIn("ocf_quality", comps)
            # ocf_quality 更优的 sh600002 复合分应更高
            self.assertGreater(res["scores"]["sh600002"]["composite"],
                               res["scores"]["sh600001"]["composite"])
            # 公告日前不可见 -> 无基本面因子
            res_early = live.score_candidates(codes, as_of="2024-03-01", weights=w,
                                              tdx_db=tdx, research_db_path=rdb)
            self.assertNotEqual(res_early["status"], "ok")
            self.assertFalse(res_early.get("scores"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestPromotionWindowIdentity(unittest.TestCase):
    def _metrics(self, **kw):
        base = {"oos_cum": 1.43, "excess_cum": 0.16, "oos_max_dd": -0.26, "oos_sharpe": 1.09,
                "max_weight": 0.22, "n_factors": 9, "oos_start": "2023-12-26",
                "oos_end": "2026-11-19", "n_periods": 36, "weights": {}}
        base.update(kw)
        return base

    def test_same_window_higher_cum_stays_pending_and_refreshes_metrics(self):
        active = self._metrics(oos_cum=1.35, excess_cum=0.13)
        prev_pending = {"passed_gate": True,
                        "metrics": self._metrics(oos_cum=1.35, excess_cum=0.13),
                        "recorded_at": "2026-12-28T10:00:00"}
        better_same_window = self._metrics(oos_cum=1.433, excess_cum=0.168)
        r = promotion.decide_promotion(better_same_window, active, prev_pending,
                                       now="2026-12-29T10:00:00")
        self.assertEqual(r["decision"], "pending")
        self.assertEqual(r["pending"]["metrics"]["oos_cum"], 1.433)
        # 下一个真正独立窗口通过 -> promote
        next_window = self._metrics(oos_cum=1.50, excess_cum=0.18, oos_end="2026-12-25")
        r2 = promotion.decide_promotion(next_window, active, r["pending"],
                                        now="2027-01-20T10:00:00")
        self.assertEqual(r2["decision"], "promote")
        self.assertIsNone(r2["pending"])
        # 同一窗口但期数不同也视为不同窗口（回归：窗口身份不只依赖收益）
        shorter = self._metrics(oos_cum=1.45, excess_cum=0.17, n_periods=35)
        r3 = promotion.decide_promotion(shorter, active, prev_pending)
        self.assertEqual(r3["decision"], "promote")


class TestOptimizeHelpers(unittest.TestCase):
    def test_cap_weights_water_fill(self):
        w = factor_optimize._cap_weights({"a": 0.7, "b": 0.2, "c": 0.1}, 0.4)
        self.assertAlmostEqual(sum(w.values()), 1.0, places=5)
        self.assertLessEqual(max(w.values()), 0.4 + 1e-9)
        self.assertAlmostEqual(w["a"], 0.4, places=5)
        self.assertAlmostEqual(w["b"], 0.4, places=5)
        self.assertAlmostEqual(w["c"], 0.2, places=5)
        # 无需封顶时保持原分布
        w2 = factor_optimize._cap_weights({"a": 0.3, "b": 0.7}, 1.0)
        self.assertAlmostEqual(w2["b"], 0.7, places=5)

    def test_estimate_weights_tstat_gate_and_icir(self):
        codes = [f"s{i}" for i in range(40)]
        rng = np.random.default_rng(7)
        vals = rng.normal(size=40)
        dates = ["d1", "d2", "d3"]
        # good: 正相关；bad: 负相关（先验 +1 应被门控掉）
        panels = {
            "good": pd.DataFrame([vals for _ in dates], index=dates, columns=codes),
            "bad": pd.DataFrame([-vals for _ in dates], index=dates, columns=codes),
        }
        fwd = pd.DataFrame([0.01 * vals + rng.normal(scale=0.001, size=40) for _ in dates],
                           index=dates, columns=codes)
        mask = pd.DataFrame(True, index=dates, columns=codes)
        w, detail = factor_optimize._estimate_weights(
            panels, {"good": 1, "bad": 1}, dates, mask, fwd,
            {"scheme": "icir", "tstat_min": 1.0, "min_stocks": 10})
        self.assertAlmostEqual(w.get("good", 0.0), 1.0, places=6)
        self.assertEqual(w.get("bad", 0.0), 0.0)
        self.assertTrue(detail["bad"]["gated_out"])
        # 仅噪声因子无正 IC -> 等权兜底
        noise = {"bad": pd.DataFrame([-vals for _ in dates], index=dates, columns=codes)}
        w2, _ = factor_optimize._estimate_weights(
            noise, {"bad": 1}, dates, mask, fwd, {"min_stocks": 10})
        self.assertAlmostEqual(w2.get("bad", 0.0), 1.0)

    def test_build_pool_mask_takes_smallest_eligible(self):
        dates = ["d1"]
        codes = ["a", "b", "c", "d"]
        elig = pd.DataFrame([[True, True, True, False]], index=dates, columns=codes)
        fwd = pd.DataFrame([[0.01, 0.01, 0.01, 0.01]], index=dates, columns=codes)
        mcap = pd.DataFrame([[400.0, 100.0, 300.0, 50.0]], index=dates, columns=codes)
        mask = factor_optimize._build_pool_mask(elig, fwd, mcap, top_n=1, pool_multiplier=2)
        self.assertEqual(set(mask.columns[mask.loc["d1"]]), {"b", "c"})


if __name__ == "__main__":
    unittest.main()
