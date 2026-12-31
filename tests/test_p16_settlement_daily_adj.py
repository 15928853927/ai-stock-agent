"""
test_p16_settlement_daily_adj.py — 今日行情仅在 daily_adj 更新时的自动结算与观察指标
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy.evolution import StrategyEvolution  # noqa: E402
from src.strategy.self_eval import settle_pending_outcomes  # noqa: E402


class TestSettlementDailyAdjFallback(unittest.TestCase):
    def test_settles_with_daily_adj_when_daily_missing_today(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tdx = root / "tdx.db"
            con = sqlite3.connect(tdx)
            con.executescript(
                "CREATE TABLE daily(code TEXT, trade_date TEXT, close REAL);"
                "CREATE TABLE daily_adj(code TEXT, trade_date TEXT, close REAL);"
            )
            con.execute("INSERT INTO daily VALUES('sh600001','2026-12-28',10.0)")
            con.execute("INSERT INTO daily_adj VALUES('sh600001','2026-12-28',10.0)")
            con.execute("INSERT INTO daily_adj VALUES('sh600001','2026-12-29',10.5)")
            con.commit()
            con.close()
            evo = StrategyEvolution(db_path=root / "evo.db")
            evo.record_signals("tail_1430", "2026-12-28", "2026-12-28T14:30:00+08:00",
                               [{"code": "sh600001", "score": 0.9, "price": 10.0,
                                 "features": {"pct_chg": 0.06, "volume_ratio": 1.8,
                                              "strength": 0.9, "vwap_above": 1,
                                              "float_mv": 5e9, "board": "sh_main"}}])
            events = settle_pending_outcomes(evo, "tail_1430", tdx_db=tdx,
                                             as_of_date="2026-12-29")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["updated"], 1)
            with evo._db() as c:
                row = c.execute(
                    "SELECT outcome_1d FROM strategy_signals WHERE strategy_id='tail_1430'"
                    " AND trade_date='2026-12-28'").fetchone()
            self.assertAlmostEqual(row["outcome_1d"], 0.05, places=6)
            st = evo.status("tail_1430")
            self.assertEqual(st["settled_signals"], 1)
            self.assertIn("observation_metrics", st)
            self.assertIsInstance(st["observation_metrics"], dict)

    def test_observation_metrics_do_not_promote_on_one_day(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            evo = StrategyEvolution(db_path=root / "evo.db")
            signals = []
            for i in range(15):
                signals.append({
                    "code": f"sh60{i:04d}", "score": 0.9 - i * 0.01, "price": 10.0,
                    "features": {"pct_chg": 0.06, "volume_ratio": 1.8, "strength": 0.9,
                                 "vwap_above": 1, "float_mv": 5e9, "board": "sh_main",
                                 "name": f"股{i}"},
                })
            evo.record_signals("tail_1430", "2026-12-28", "2026-12-28T14:30:00+08:00", signals)
            outcomes = {s["code"]: {"return_1d": 0.01} for s in signals}
            ev = evo.ingest_outcomes("tail_1430", "2026-12-28", outcomes, auto_evolve=True)
            evo_res = ev["evolution"]
            self.assertFalse(evo_res["changed"])
            self.assertEqual(evo_res["action"], "insufficient_samples")
            self.assertIn("avg_net_return", evo_res["metrics"])
            self.assertLessEqual(evo_res["metrics"]["selected_trades"], 2)
            self.assertEqual(len(evo.list_versions("tail_1430")), 1)


if __name__ == "__main__":
    unittest.main()
