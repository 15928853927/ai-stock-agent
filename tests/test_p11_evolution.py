"""
test_p11_evolution.py — 自我进化内核测试（自动逻辑迭代/参数调参/回滚/延迟/日度自评）
"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import auction_momentum, evolution, schema, self_eval  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _auction_feature(kind: str, code: str, day: int) -> dict:
    if kind == "A":
        vol, strength, fmv, yamt = 0.25, 0.0, 5.5e9, 1.0e9
    else:
        vol, strength, fmv, yamt = 0.08, 1.0, 15.0e9, 4.5e8
    return {
        "code": code, "name": f"{kind}-{code}", "board": "sh_main", "is_st": False,
        "price": 10.3, "pre_close": 10.0, "change_pct": 0.0425, "auction_gap": 0.0425,
        "auction_vol_ratio": vol, "strength": strength, "float_mv": fmv,
        "listed_days": 1000.0, "yesterday_limit_up": True, "yesterday_boards": 1,
        "yesterday_amount": yamt, "yesterday_turnover": yamt / fmv,
        "yesterday_pct_chg": 10.0, "missing_fields": [],
        "snapshot_ts": f"2026-11-{day:02d}T09:24:30+08:00",
    }


class TestEvolutionAutoLogicPromotionAndRollback(unittest.TestCase):
    def test_auto_promote_logic_profile_then_rollback(self):
        rules = _rules()
        rules["auction_momentum"]["max_positions"] = 1
        rules["evolution"].update({
            "min_samples_for_update": 6, "min_days_for_update": 4,
            "min_improvement": 0.002, "max_changes_per_day": 1,
            "max_response_latency_seconds": 300, "rollback_min_samples": 4,
            "rollback_net_return_threshold": -0.005,
            "param_bounds": {}, "logic_profiles": ["linear_v1", "trend_tilt_v2"],
        })
        with tempfile.TemporaryDirectory() as td:
            evo = evolution.StrategyEvolution(db_path=Path(td) / "evo.db", rules=rules)
            active = evo.ensure_strategy("auction_momentum", rules["auction_momentum"])
            self.assertEqual(active["version"], "v1")
            # 确认线性剖面选 A，趋势倾斜剖面选 B
            fa, fb = _auction_feature("A", "sh600001", 1), _auction_feature("B", "sh600002", 1)
            self.assertGreater(auction_momentum.score_features(fa, active["params"], "linear_v1"),
                               auction_momentum.score_features(fb, active["params"], "linear_v1"))
            self.assertGreater(auction_momentum.score_features(fb, active["params"], "trend_tilt_v2"),
                               auction_momentum.score_features(fa, active["params"], "trend_tilt_v2"))
            dates = [f"2026-11-{d:02d}" for d in range(2, 8)]
            for d in dates:
                evo.record_signals("auction_momentum", d, f"{d}T09:24:30+08:00", [
                    {"code": "sh600001", "score": 0.75, "price": 10.3,
                     "features": _auction_feature("A", "sh600001", int(d[-2:]))},
                    {"code": "sh600002", "score": 0.70, "price": 10.3,
                     "features": _auction_feature("B", "sh600002", int(d[-2:]))},
                ], version="v1")
            now = datetime(2026, 11, 8, 15, 5, tzinfo=CN)
            last = None
            for i, d in enumerate(dates):
                res = evo.ingest_outcomes(
                    "auction_momentum", d,
                    {"sh600001": {"return_1d": -0.05, "return_3d": -0.02},
                     "sh600002": {"return_1d": 0.10, "return_3d": 0.12}},
                    at=now)
                self.assertTrue(res["latency_ok"])
                self.assertLess(res["latency_ms"], 300_000)
                last = res
            self.assertEqual(last["updated"], 2)
            ev = last["evolution"]
            self.assertTrue(ev["changed"])
            self.assertEqual(ev["action"], "promote")
            self.assertEqual(ev["logic_profile"], "trend_tilt_v2")
            self.assertEqual(ev["to"], "v2")
            active2 = evo.get_active("auction_momentum")
            self.assertEqual(active2["version"], "v2")
            self.assertEqual(active2["logic_profile"], "trend_tilt_v2")
            self.assertGreater(active2["metrics"]["objective"], 0.0)
            st = evo.status("auction_momentum")
            self.assertGreater(st["objective_improvement_vs_baseline"], 0.05)
            self.assertEqual(st["version_count"], 2)
            self.assertTrue(any(x["action"] == "promote" for x in st["recent_evolution_log"]))
            # v2 实盘样本恶化 -> 自动回滚 v1
            neg_dates = [f"2026-11-{d:02d}" for d in range(9, 13)]
            for d in neg_dates:
                evo.record_signals("auction_momentum", d, f"{d}T09:24:30+08:00", [
                    {"code": "sh600009", "score": 0.7, "price": 10.3,
                     "features": _auction_feature("A", "sh600009", 9)},
                ], version="v2")
            rb = None
            for d in neg_dates:
                rb = evo.ingest_outcomes("auction_momentum", d,
                                         {"sh600009": {"return_1d": -0.08}}, at=now)
            self.assertEqual(rb["evolution"]["action"], "rollback")
            self.assertEqual(evo.get_active("auction_momentum")["version"], "v1")


class TestEvolutionAutoParamTuning(unittest.TestCase):
    def test_auto_tune_min_score_parameter(self):
        rules = _rules()
        rules["auction_momentum"]["max_positions"] = 2
        rules["evolution"].update({
            "min_samples_for_update": 10, "min_days_for_update": 4,
            "min_improvement": 0.0005, "max_param_step_pct": 0.20,
            "max_changes_per_day": 1, "param_bounds": {
                "auction_momentum": {"min_score": [0.45, 0.70]}},
            "logic_profiles": ["linear_v1"],
        })

        def fake_filter(f, params):
            if f.get("x", 0) < float(params.get("min_score", 0.55)):
                return ["low_score"]
            return []

        def fake_score(f, params, profile="linear_v1"):
            return float(f.get("x", 0))

        with tempfile.TemporaryDirectory() as td:
            evo = evolution.StrategyEvolution(db_path=Path(td) / "evo.db", rules=rules)
            active = evo.ensure_strategy("auction_momentum", rules["auction_momentum"])
            self.assertAlmostEqual(float(active["params"]["min_score"]), 0.55)
            dates = [f"2026-10-{d:02d}" for d in range(8, 14)]
            for i, d in enumerate(dates):
                bad_x = 0.64 if i == 0 else 0.68
                evo.record_signals("auction_momentum", d, f"{d}T09:24:30+08:00", [
                    {"code": "sh600001", "score": 0.75, "price": 10.0,
                     "features": {"x": 0.75, "code": "sh600001"}},
                    {"code": "sh600002", "score": bad_x, "price": 10.0,
                     "features": {"x": bad_x, "code": "sh600002"}},
                ], version="v1")
            now = datetime(2026, 10, 15, 15, 5, tzinfo=CN)
            with mock.patch.object(auction_momentum, "filter_features", side_effect=fake_filter), \
                 mock.patch.object(auction_momentum, "score_features", side_effect=fake_score):
                last = None
                for d in dates:
                    last = evo.ingest_outcomes(
                        "auction_momentum", d,
                        {"sh600001": {"return_1d": 0.10},
                         "sh600002": {"return_1d": -0.15}}, at=now)
                self.assertEqual(last["evolution"]["action"], "promote")
                self.assertTrue(last["latency_ok"])
                self.assertLess(last["latency_ms"], 300_000)
                active2 = evo.get_active("auction_momentum")
                self.assertEqual(active2["version"], "v2")
                self.assertGreater(float(active2["params"]["min_score"]), 0.55)
                self.assertLessEqual(float(active2["params"]["min_score"]), 0.70)
                self.assertIn("min_score", last["evolution"]["change"])
                st = evo.status("auction_momentum")
                self.assertGreater(st["metrics"]["objective"],
                                   st["baseline_metrics"]["objective"])


class TestDailySelfEvaluation(unittest.TestCase):
    def _make_tdx(self, path: Path):
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE daily (code TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
              close REAL, pre_close REAL, pct_chg REAL, volume REAL, amount REAL);
            CREATE TABLE symbols (code TEXT, board TEXT, first_date TEXT, last_date TEXT);
        """)
        conn.executemany(
            "INSERT INTO symbols VALUES (?,?,?,?)",
            [("sh000001", "index", "1990-12-19", "2026-12-25"),
             ("sh600001", "sh_main", "2020-01-01", "2026-12-25")])
        rows = [
            ("sh000001", "2026-12-24", 3000, 3010, 2990, 3000, 2990, 0.33, 1e8, 1e11),
            ("sh000001", "2026-12-25", 3001, 3020, 3000, 3010, 3000, 0.33, 1e8, 1e11),
            ("sh600001", "2026-12-24", 10, 10.2, 9.9, 10.0, 9.9, 1.0, 1e6, 1e7),
            ("sh600001", "2026-12-25", 10.1, 11.0, 10.0, 11.0, 10.0, 10.0, 2e6, 2e7),
        ]
        conn.executemany("INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

    def test_self_eval_report_and_auto_settlement(self):
        rules = _rules()
        rules["evolution"]["self_eval_dir"] = "data/research"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "evo.db"
            tdx = root / "tdx.db"
            self._make_tdx(tdx)
            evo = evolution.StrategyEvolution(db_path=db, rules=rules)
            evo.ensure_strategy("auction_momentum", rules["auction_momentum"])
            evo.ensure_strategy("tail_1430", rules["tail_1430"])
            evo.record_signals("auction_momentum", "2026-12-24",
                               "2026-12-24T09:24:30+08:00", [
                                   {"code": "sh600001", "score": 0.7, "price": 10.0,
                                    "features": {"x": 1}}], version="v1")
            for sid in ("auction_momentum", "tail_1430"):
                plan = schema.build_plan(
                    strategy_id=sid, trade_date="2026-12-25",
                    as_of="2026-12-25T14:30:00+08:00", status="ok",
                    data_quality={"coverage": 1.0, "freshness_ok": True,
                                  "requested": 1, "valid_rows": 1},
                    candidates=[])
                schema.save_plan(plan, base_dir=root)
            now = datetime(2026, 12, 25, 15, 30, tzinfo=CN)
            rep = self_eval.run_daily_self_eval(
                "2026-12-25", rules=rules, db_path=db, base_dir=root,
                tdx_db=tdx, now=now, settle=True)
            self.assertEqual(rep["report_type"], "daily_self_evaluation")
            self.assertIn("auction_momentum", rep["strategy_results"])
            self.assertIn("tail_1430", rep["strategy_results"])
            self.assertTrue((root / "data" / "research" / "daily_self_eval_2026-12-25.json").exists())
            self.assertTrue((root / "data" / "research" / "daily_self_eval_2026-12-25.md").exists())
            self.assertTrue(rep["improvement_actions"])
            for a in rep["improvement_actions"]:
                self.assertTrue(a["within_24h"])
                self.assertIsNotNone(a["due_at"])
            due = datetime.fromisoformat(rep["improvement_actions"][0]["due_at"])
            self.assertLessEqual((due - now).total_seconds(), 24 * 3600 + 1)
            # 自动结算 T+1：买入 10，12-25 收盘 11 -> +10%
            st = evo.status("auction_momentum")
            self.assertEqual(st["settled_signals"], 1)
            self.assertTrue(any(e.get("updated", 0) >= 1 for e in rep["settlement_events"]))
            self.assertTrue(any(c["name"] == "plan_exists" and c["status"] == "pass"
                                for c in rep["checks"]))


if __name__ == "__main__":
    unittest.main()
