"""
test_p12_swing.py — 波段选股子模块离线测试
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data import intraday_collector  # noqa: E402
from src.strategy import budget, evolution, features, runner, schema, swing_selector  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _bars(downtrend: bool = False) -> list[dict]:
    closes = []
    if downtrend:
        for i in range(70):
            closes.append(12.0 - 0.04 * i)
    else:
        for i in range(60):
            closes.append(8.0 + 0.03 * i)       # 8.0 -> 9.77
        for i in range(7):
            closes.append(9.8 + 0.08 * i)       # -> 10.28
        closes.extend([10.25, 10.15, 9.95, 9.90])  # 温和回踩
    bars = []
    for i, c in enumerate(closes):
        bars.append({
            "trade_date": f"2026-{9 + i // 30:02d}-{1 + i % 28:02d}",
            "open": round(c * 0.995, 2), "high": round(c * 1.015, 2),
            "low": round(c * 0.985, 2), "close": round(c, 2),
            "volume": 20_000_000.0, "amount": 200_000_000.0,
        })
    return bars


def _snap(code="sh600001", name="波段股份", **kw) -> dict:
    row = {
        "code": code, "name": name, "price": 10.05, "pre_close": 10.0,
        "open": 10.0, "high": 10.1, "low": 9.95,
        "volume": 20_000_000.0, "amount": 200_000_000.0,
        "turnover": 0.025, "float_mv": 8_000_000_000.0,
        "change_pct": 0.005, "vwap": 10.0, "is_st": False,
        "timestamp": "2026-12-28T15:00:00+08:00",
    }
    row.update(kw)
    return row


def _meta(code="sh600001", **kw) -> dict:
    d = {"name": "波段股份", "is_st": False, "listed_years": 5.0,
         "float_mv": 8_000_000_000.0}
    d.update(kw)
    return d


class TestSwingConfigAndBudget(unittest.TestCase):
    def test_strategy_registered_and_config_present(self):
        self.assertIn("swing_selector", schema.STRATEGY_IDS)
        rules = _rules()
        cfg = rules["swing_selector"]
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["paper_only"])
        self.assertEqual(cfg["max_hold_days"], 20)
        self.assertIn("swing_selector", rules["strategy_budget"])
        self.assertEqual(intraday_collector.WINDOWS["swing_selector"], ("15:00", "15:30"))

    def test_budget_respects_total_cap_with_intraday(self):
        rules = _rules()
        b = budget.compute_budget(
            rules, "swing_selector", 1,
            occupied_weight={"auction_momentum": 0.40, "tail_1430": 0.30})
        # 总上限 0.80 - 已占 0.70 = 0.10
        self.assertAlmostEqual(b["strategy_room"], 0.10, places=6)
        b2 = budget.compute_budget(rules, "swing_selector", 1)
        # 小资金集中化：单策略上限提升到 0.50（单票 0.40、全局最多 2 仓）
        self.assertAlmostEqual(b2["strategy_room"], 0.50, places=6)


class TestSwingEngine(unittest.TestCase):
    def _run(self, snaps=None, bars=None, **kw):
        return swing_selector.run(
            snaps if snaps is not None else [_snap()],
            trade_date="2026-12-28", as_of="2026-12-28T15:05:00+08:00",
            rules=_rules(),
            adj_bars=bars if bars is not None else {"sh600001": _bars()},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            now=datetime(2026, 12, 28, 15, 5, 5, tzinfo=CN), requested_count=1, **kw)

    def test_basic_candidate(self):
        plan = self._run()
        self.assertEqual(plan["status"], "ok", msg=plan.get("warnings"))
        self.assertEqual(len(plan["candidates"]), 1, msg=plan.get("rejected"))
        c = plan["candidates"][0]
        self.assertEqual(c["code"], "sh600001")
        self.assertEqual(c["suggested_qty"] % 100, 0)
        self.assertEqual(c["max_hold_days"], 20)
        self.assertIn("波段持有5-20交易日", c["risk_flags"])
        self.assertAlmostEqual(c["stop_loss_pct"], -0.07)
        self.assertGreater(c["score"], 0.55)

    def test_filter_rejects_downtrend_st_and_board(self):
        plan = self._run(bars={"sh600001": _bars(downtrend=True)})
        self.assertEqual(plan["candidates"], [])
        plan = self._run(snaps=[_snap(name="ST波段", is_st=True)])
        self.assertEqual(plan["candidates"], [])
        plan = self._run(snaps=[_snap(code="sz300001", name="创业板")])
        self.assertEqual(plan["candidates"], [])

    def test_stale_and_coverage_block(self):
        plan = swing_selector.run(
            [_snap()], trade_date="2026-12-28", as_of="2026-12-28T15:05:00+08:00",
            rules=_rules(), adj_bars={"sh600001": _bars()},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            now=datetime(2026, 12, 28, 18, 0, 0, tzinfo=CN), requested_count=1)
        self.assertEqual(plan["status"], "stale")
        self.assertEqual(plan["candidates"], [])
        plan = swing_selector.run(
            [_snap()], trade_date="2026-12-28", as_of="2026-12-28T15:05:00+08:00",
            rules=_rules(), adj_bars={"sh600001": _bars()},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            now=datetime(2026, 12, 28, 15, 5, 5, tzinfo=CN), requested_count=10)
        self.assertEqual(plan["status"], "degraded")
        self.assertEqual(plan["candidates"], [])

    def test_history_insufficient_rejected(self):
        feat, missing = features.build_swing_features(
            "sh600001", _snap(), _bars()[:20], _meta(),
            {"board": "sh_main", "first_date": "2018-01-01"}, trade_date="2026-12-28")
        self.assertIn("history_bars", missing)
        self.assertTrue(swing_selector.filter_features(
            dict(feat, missing_fields=missing), _rules()["swing_selector"]))

    def test_runner_persist_signals_and_replay(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "evo.db"
            plan = runner.run_strategy(
                "swing_selector", snapshots=[_snap()], trade_date="2026-12-28",
                as_of="2026-12-28T15:05:00+08:00", rules=rules, db_path=db,
                adj_bars={"sh600001": _bars()},
                universe_meta={"sh600001": _meta()},
                symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
                now=datetime(2026, 12, 28, 15, 5, 5, tzinfo=CN), requested_count=1,
                session_phase="offline_simulation", base_dir=Path(td))
            self.assertEqual(plan["status"], "ok")
            self.assertTrue(plan["expires_at"].startswith("2026-12-29T15:00"))
            saved = schema.load_latest_plan("swing_selector", Path(td))
            self.assertEqual(saved["evolution"]["version"], "v1")
            st = evolution.StrategyEvolution(db_path=db, rules=rules).status("swing_selector")
            self.assertEqual(st["total_signals"], 1)
            # 进化 replay 可对 swing 模块重放
            evo = evolution.StrategyEvolution(db_path=db, rules=rules)
            rows, _ = swing_selector.build_features(
                [_snap()], trade_date="2026-12-28",
                adj_bars={"sh600001": _bars()},
                universe_meta={"sh600001": _meta()},
                symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}})
            sig = [{"trade_date": "2026-12-28", "code": "sh600001", "outcome_1d": 0.02,
                    "features": rows[0]}]
            m = evo.replay("swing_selector", rules["swing_selector"], "linear_v1", sig)
            self.assertGreater(m["n_trades"], 0)

    def test_frontend_has_swing_tab(self):
        html = (BASE_DIR / "frontend" / "strategy.html").read_text(encoding="utf-8")
        js = (BASE_DIR / "frontend" / "js" / "strategy_panel.js").read_text(encoding="utf-8")
        self.assertIn('data-id="swing_selector"', html)
        self.assertIn("swing_selector", js)
        self.assertIn("波段选股", js)


if __name__ == "__main__":
    unittest.main()
