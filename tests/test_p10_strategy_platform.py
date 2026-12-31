"""
test_p10_strategy_platform.py — 竞价/尾盘策略平台离线单测（schema/预算/引擎/采集/API）
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data import intraday_collector  # noqa: E402
from src.strategy import auction_momentum, budget, evolution, features, runner, schema, tail_1430  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _bars(code="sh600001", limit_up=True, vol=100_000_000.0, amount=1_000_000_000.0):
    if limit_up:
        bars = [
            {"trade_date": "2026-12-22", "open": 8.4, "high": 8.6, "low": 8.3, "close": 8.5,
             "pre_close": 8.4, "pct_chg": 1.19, "volume": 80_000_000.0, "amount": 700_000_000.0},
            {"trade_date": "2026-12-23", "open": 8.55, "high": 9.35, "low": 8.5, "close": 9.35,
             "pre_close": 8.5, "pct_chg": 10.0, "volume": 90_000_000.0, "amount": 850_000_000.0},
            {"trade_date": "2026-12-24", "open": 9.4, "high": 10.0, "low": 9.3, "close": 10.0,
             "pre_close": 9.35, "pct_chg": 6.95, "volume": 95_000_000.0, "amount": 900_000_000.0},
        ]
        # 让最后一日恰好涨停：9.09*1.1 -> 10.00
        bars[-1].update({"pre_close": 9.09, "pct_chg": 10.01, "close": 10.0, "high": 10.0,
                         "low": 9.6, "volume": vol, "amount": amount})
    else:
        bars = [
            {"trade_date": "2026-12-23", "open": 9.0, "high": 9.4, "low": 8.9, "close": 9.2,
             "pre_close": 9.0, "pct_chg": 2.22, "volume": 80_000_000.0, "amount": 700_000_000.0},
            {"trade_date": "2026-12-24", "open": 9.25, "high": 9.6, "low": 9.1, "close": 9.4,
             "pre_close": 9.2, "pct_chg": 2.17, "volume": 85_000_000.0, "amount": 750_000_000.0},
        ]
    return bars


def _snap(code="sh600001", name="测试股份", price=10.3, pre_close=10.0, **kw):
    row = {
        "code": code, "name": name, "price": price, "pre_close": pre_close,
        "open": 10.2, "high": 10.4, "low": 10.1,
        "volume": 12_000_000.0, "amount": 120_000_000.0,
        "turnover": 0.02, "float_mv": 5_500_000_000.0,
        "change_pct": price / pre_close - 1.0, "vwap": 10.2,
        "is_st": False, "timestamp": "2026-12-28T09:24:30+08:00",
    }
    row.update(kw)
    return row


def _meta(code="sh600001", **kw):
    d = {"name": "测试股份", "is_st": False, "listed_years": 5.0,
         "float_mv": 5_500_000_000.0}
    d.update(kw)
    return d


class TestSchema(unittest.TestCase):
    def test_plan_validation_and_atomic_write(self):
        plan = schema.build_plan(
            strategy_id="auction_momentum", trade_date="2026-12-28",
            as_of="2026-12-28T09:24:30+08:00", status="ok",
            data_quality={"coverage": 1.0}, candidates=[])
        self.assertEqual(schema.validate_plan(plan), [])
        plan["candidates"].append({
            "code": "sh600001", "name": "测试", "rank": 1, "score": 0.8,
            "reference_price": 10.0, "suggested_qty": 200, "position_weight": 0.2,
            "reasons": [], "risk_flags": []})
        self.assertEqual(schema.validate_plan(plan), [])
        with tempfile.TemporaryDirectory() as td:
            lp, hp = schema.save_plan(plan, base_dir=Path(td))
            self.assertTrue(lp.exists() and hp.exists())
            self.assertEqual(schema.load_latest_plan("auction_momentum", Path(td))["schema_version"], "1.0")
            self.assertEqual(schema.load_history_plan("auction_momentum", "2026-12-28", Path(td))["trade_date"], "2026-12-28")

    def test_invalid_plan_rejected(self):
        plan = schema.build_plan(strategy_id="auction_momentum", trade_date="2026-12-28",
                                 as_of="2026-12-28T09:24:30+08:00", status="ok")
        plan["candidates"] = [{"code": "sh600001", "suggested_qty": 150}]
        errs = schema.validate_plan(plan)
        self.assertTrue(any("100" in e for e in errs))
        with self.assertRaises(ValueError):
            schema.save_plan(plan)


class TestBudget(unittest.TestCase):
    def test_combined_intraday_cap_and_lots(self):
        rules = _rules()
        b = budget.compute_budget(rules, "tail_1430", 1, occupied_weight={"auction_momentum": 0.60})
        # 总上限 0.70 - 竞价已占 0.60 = 0.10，尾盘不能再用 0.30
        self.assertAlmostEqual(b["strategy_room"], 0.10, places=6)
        cands = [{"code": "sh600001", "name": "A", "score": 0.9, "reference_price": 6.0}]
        alloc, info = budget.allocate_positions(cands, rules, "tail_1430",
                                                occupied_weight={"auction_momentum": 0.60})
        self.assertLessEqual(info["allocated_weight"], 0.10 + 1e-6)
        for c in alloc:
            self.assertEqual(c["suggested_qty"] % 100, 0)
            self.assertGreaterEqual(c["suggested_amount"], rules["strategy_budget"]["min_order_amount"])

    def test_auction_budget_limits_positions(self):
        rules = _rules()
        cands = [{"code": f"sh60000{i}", "name": f"B{i}", "score": 0.9 - i * 0.01,
                  "reference_price": 5.0} for i in range(4)]
        alloc, info = budget.allocate_positions(cands, rules, "auction_momentum")
        self.assertLessEqual(len(alloc), rules["strategy_budget"]["auction_momentum"]["max_positions"])
        self.assertLessEqual(info["allocated_weight"], 0.40 + 1e-6)


class TestAuctionEngine(unittest.TestCase):
    def _run(self, snaps=None, bars=None, **kw):
        rules = _rules()
        bars = bars if bars is not None else {"sh600001": _bars()}
        snaps = snaps if snaps is not None else [_snap()]
        return auction_momentum.run(
            snaps, trade_date="2026-12-28", as_of="2026-12-28T09:24:30+08:00", rules=rules,
            daily_bars=bars, universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
            now=datetime(2026, 12, 28, 9, 24, 40, tzinfo=CN), requested_count=1,
            session_phase="live_intraday")

    def test_basic_candidate_and_qty(self):
        plan = self._run()
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(plan["data_quality"]["coverage"], 1.0)
        self.assertEqual(len(plan["candidates"]), 1)
        c = plan["candidates"][0]
        self.assertEqual(c["code"], "sh600001")
        self.assertEqual(c["suggested_qty"] % 100, 0)
        self.assertGreater(c["score"], 0.55)

    def test_hard_filters_reject(self):
        bads = [
            _snap(name="ST测试", **{"is_st": True}),
            _snap(code="sz300001", name="创业板"),
            _snap(price=10.9, change_pct=0.09),  # 高开超上限
        ]
        for s in bads:
            plan = self._run(snaps=[s])
            self.assertEqual(plan["candidates"], [], msg=str(s))
        # 昨日未涨停
        plan = self._run(bars={"sh600001": _bars(limit_up=False)})
        self.assertEqual(plan["candidates"], [])

    def test_stale_blocks_signal(self):
        rules = _rules()
        plan = auction_momentum.run(
            [_snap()], trade_date="2026-12-28", as_of="2026-12-28T09:24:30+08:00",
            rules=rules, daily_bars={"sh600001": _bars()},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
            now=datetime(2026, 12, 28, 9, 40, 0, tzinfo=CN), requested_count=1)
        self.assertEqual(plan["status"], "stale")
        self.assertEqual(plan["candidates"], [])
        self.assertTrue(plan["warnings"])

    def test_coverage_degraded_blocks_signal(self):
        plan = auction_momentum.run(
            [_snap()], trade_date="2026-12-28", as_of="2026-12-28T09:24:30+08:00",
            rules=_rules(), daily_bars={"sh600001": _bars()},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
            now=datetime(2026, 12, 28, 9, 24, 40, tzinfo=CN), requested_count=10)
        self.assertEqual(plan["status"], "degraded")
        self.assertEqual(plan["candidates"], [])


class TestTailEngine(unittest.TestCase):
    def _snap(self, **kw):
        row = _snap(price=10.5, pre_close=10.0, open=10.0, high=10.6, low=9.9,
                    volume=300_000_000.0, amount=315_000_000.0, vwap=10.2,
                    volume_ratio=1.8)
        row.update(kw)
        return row

    def _bars(self):
        return {"sh600001": [
            {"trade_date": "2026-12-23", "open": 9.0, "high": 9.4, "low": 8.9, "close": 9.2,
             "pre_close": 9.0, "pct_chg": 2.2, "volume": 150_000_000.0, "amount": 150_000_000.0},
            {"trade_date": "2026-12-24", "open": 9.25, "high": 9.6, "low": 9.1, "close": 9.4,
             "pre_close": 9.2, "pct_chg": 2.2, "volume": 160_000_000.0, "amount": 160_000_000.0},
            {"trade_date": "2026-12-25", "open": 9.45, "high": 9.8, "low": 9.4, "close": 9.75,
             "pre_close": 9.4, "pct_chg": 3.7, "volume": 170_000_000.0, "amount": 170_000_000.0},
        ]}

    def _run(self, snaps=None, bars=None, **kw):
        return tail_1430.run(
            snaps if snaps is not None else [self._snap()],
            trade_date="2026-12-28", as_of="2026-12-28T14:30:00+08:00", rules=_rules(),
            daily_bars=bars if bars is not None else self._bars(),
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
            now=datetime(2026, 12, 28, 14, 30, 5, tzinfo=CN), requested_count=1)

    def test_basic_candidate(self):
        plan = self._run()
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(len(plan["candidates"]), 1)
        c = plan["candidates"][0]
        self.assertEqual(c["code"], "sh600001")
        self.assertEqual(c["suggested_qty"] % 100, 0)
        self.assertIn("隔夜T+1风险", c["risk_flags"])

    def test_tail_filters(self):
        # 跌破分时均价
        plan = self._run(snaps=[self._snap(price=10.1, vwap=10.2)])
        self.assertEqual(plan["candidates"], [])
        # 涨停不可买
        plan = self._run(snaps=[self._snap(price=11.0, change_pct=0.10, high=11.0)])
        self.assertEqual(plan["candidates"], [])
        # 回撤过大
        plan = self._run(snaps=[self._snap(high=10.9, price=10.5)])
        self.assertEqual(plan["candidates"], [])

    def test_proxy_source_recorded(self):
        plan = self._run()
        c = plan["candidates"][0]
        self.assertEqual(c["features"]["ret_30m_source"], "open_proxy")


class TestCollectorAndRunner(unittest.TestCase):
    def test_delisted_symbol_excluded_from_universe(self):
        self.assertFalse(intraday_collector._symbol_is_current(
            {"last_date": "2010-02-03"}, "2026-12-28"))
        self.assertTrue(intraday_collector._symbol_is_current(
            {"last_date": "2026-12-25"}, "2026-12-28"))
        self.assertTrue(intraday_collector._symbol_is_current({}, "2026-12-28"))

    def test_collector_injected_provider_and_window_guard(self):
        rules = _rules()
        codes = ["sh600001", "sh600002"]
        def provider(cs):
            return {c: _snap(code=c) for c in cs}
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                intraday_collector.collect_snapshot(
                    "auction_momentum", trade_date="2026-12-28",
                    as_of="2026-12-28T23:00:00+08:00", rules=rules, codes=codes,
                    provider=provider, root=Path(td),
                    now=datetime(2026, 12, 28, 23, 0, tzinfo=CN))
            out = intraday_collector.collect_snapshot(
                "auction_momentum", trade_date="2026-12-28",
                as_of="2026-12-28T09:24:30+08:00", rules=rules, codes=codes,
                provider=provider, root=Path(td), allow_out_of_window=True,
                now=datetime(2026, 12, 28, 23, 0, tzinfo=CN))
            self.assertEqual(out["coverage"], 1.0)
            self.assertEqual(out["session_phase"], "offline_simulation")
            rows = intraday_collector.load_snapshot("auction_momentum", "2026-12-28", Path(td))
            self.assertEqual(len(rows), 2)

    def test_noise_missing_is_retried_and_coverage_honest(self):
        rules = _rules()
        calls = {"n": 0}
        def provider(cs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {c: _snap(code=c) for c in cs[:1]}
            return {c: _snap(code=c) for c in cs}
        with tempfile.TemporaryDirectory() as td:
            out = intraday_collector.collect_snapshot(
                "tail_1430", trade_date="2026-12-28", as_of="2026-12-28T14:30:00+08:00",
                rules=rules, codes=["sh600001", "sh600002"], provider=provider,
                root=Path(td), allow_out_of_window=True, retries=1)
            self.assertEqual(out["coverage"], 1.0)
            self.assertGreaterEqual(calls["n"], 2)

    def test_runner_persists_plan_and_experience(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "evo.db"
            plan = runner.run_strategy(
                "auction_momentum", snapshots=[_snap()], trade_date="2026-12-28",
                as_of="2026-12-28T09:24:30+08:00", rules=rules, db_path=db,
                daily_bars={"sh600001": _bars()},
                universe_meta={"sh600001": _meta()},
                symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
                now=datetime(2026, 12, 28, 9, 24, 40, tzinfo=CN), requested_count=1,
                session_phase="offline_simulation", base_dir=Path(td))
            self.assertEqual(plan["status"], "ok")
            lp = schema.load_latest_plan("auction_momentum", Path(td))
            self.assertEqual(lp["evolution"]["version"], "v1")
            self.assertNotIn("signal_pool", lp["evolution"])
            self.assertFalse((Path(td) / "data" / "output" / "rebalance_plan.json").exists())
            status = evolution.StrategyEvolution(db_path=db, rules=rules).status("auction_momentum")
            self.assertEqual(status["total_signals"], 1)
            self.assertIsNotNone(status["latest_collection"])
            self.assertEqual(status["latest_collection"]["coverage"], 1.0)


class TestFrontendStrategyAPI(unittest.TestCase):
    def test_static_page_and_api_routes(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("serve_mod", BASE_DIR / "frontend" / "serve.py")
        serve = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(serve)
        fake = schema.build_plan(
            strategy_id="tail_1430", trade_date="2026-12-28",
            as_of="2026-12-28T14:30:00+08:00", status="ok",
            data_quality={"coverage": 1.0}, candidates=[])
        with mock.patch.object(serve, "strategy_load_latest", return_value=fake), \
             mock.patch.object(serve, "strategy_list_plans", return_value=[
                 {"strategy_id": "tail_1430", "exists": True, "status": "ok"}]):
            srv = serve.create_server("127.0.0.1", 0, max_workers=8)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(base + "/api/strategy/list", timeout=5) as r:
                    obj = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(obj["strategies"][0]["strategy_id"], "tail_1430")
                with urllib.request.urlopen(base + "/api/strategy/tail_1430/latest", timeout=5) as r:
                    obj = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(obj["strategy_id"], "tail_1430")
                with urllib.request.urlopen(base + "/frontend/strategy.html", timeout=5) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("竞价 / 尾盘 / 波段独立策略面板", html)
                with urllib.request.urlopen(base + "/frontend/js/strategy_panel.js", timeout=5) as r:
                    self.assertIn("loadActive", r.read().decode("utf-8"))
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(base + "/api/strategy/bad/latest", timeout=5)
                self.assertEqual(cm.exception.code, 404)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
