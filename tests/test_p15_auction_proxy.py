"""
test_p15_auction_proxy.py — 竞价策略候选池诊断、盘后代理与真实竞价采集时点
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

from src.strategy import auction_momentum, features, matcher, runner, schema  # noqa: E402
from scripts import strategy_daemon  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _bars(limit_up=True, vol=100_000_000.0, amount=1_000_000_000.0):
    bars = [
        {"trade_date": "2026-12-22", "open": 8.4, "high": 8.6, "low": 8.3, "close": 8.5,
         "pre_close": 8.4, "pct_chg": 1.19, "volume": 80_000_000.0, "amount": 700_000_000.0},
        {"trade_date": "2026-12-23", "open": 8.55, "high": 9.35, "low": 8.5, "close": 9.35,
         "pre_close": 8.5, "pct_chg": 10.0, "volume": 90_000_000.0, "amount": 850_000_000.0},
        {"trade_date": "2026-12-24", "open": 9.4, "high": 10.0, "low": 9.3, "close": 10.0,
         "pre_close": 9.09, "pct_chg": 10.01, "volume": vol, "amount": amount},
    ]
    if not limit_up:
        bars[-1].update({"pre_close": 9.4, "pct_chg": 6.38, "close": 10.0})
    return bars


def _snap(code="sh600001", name="测试股份", price=10.3, pre_close=10.0, **kw):
    row = {
        "code": code, "name": name, "price": price, "pre_close": pre_close,
        "open": 10.25, "high": 10.4, "low": 10.1,
        # 全日成交量/昨日成交量=0.8，明显不是 9:25 竞价量比
        "volume": 80_000_000.0, "amount": 120_000_000.0,
        "turnover": 0.02, "float_mv": 5_500_000_000.0,
        "change_pct": price / pre_close - 1.0, "vwap": 10.2,
        "is_st": False, "timestamp": "2026-12-28T09:25:05+08:00",
    }
    row.update(kw)
    return row


def _meta(code="sh600001", **kw):
    d = {"name": "测试股份", "is_st": False, "listed_years": 5.0,
         "float_mv": 5_500_000_000.0}
    d.update(kw)
    return d


class TestAuctionCandidatePool(unittest.TestCase):
    def test_open_gap_feature_is_real_open_vs_pre_close(self):
        rows, q = auction_momentum.build_features(
            [_snap(open=10.25, pre_close=10.0)], trade_date="2026-12-28",
            daily_bars={"sh600001": _bars()}, universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}})
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["open_gap"], 0.025, places=4)
        self.assertAlmostEqual(rows[0]["auction_gap"], 0.03, places=4)
        self.assertAlmostEqual(rows[0]["auction_vol_ratio"], 0.8, places=3)

    def test_live_mode_rejects_full_day_volume_as_auction_ratio(self):
        rules = _rules()
        plan = auction_momentum.run(
            [_snap()], trade_date="2026-12-28", as_of="2026-12-28T09:25:05+08:00",
            rules=rules, daily_bars={"sh600001": _bars(limit_up=True)},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            requested_count=1, session_phase="live_intraday")
        self.assertFalse(plan["proxy_mode"])
        self.assertEqual(plan["candidates"], [])
        self.assertIn(plan["status"], ("ok", "no_candidate"))
        self.assertIn("竞价量比不符", plan["candidate_pool"]["by_reason"])
        self.assertGreater(plan["candidate_pool"]["yesterday_limit_up"], 0)

    def test_offline_proxy_uses_open_gap_and_marks_candidates(self):
        rules = _rules()
        plan = auction_momentum.run(
            [_snap()], trade_date="2026-12-28", as_of="2026-12-28T23:45:00+08:00",
            rules=rules, daily_bars={"sh600001": _bars(limit_up=True)},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            requested_count=1, session_phase="offline_simulation")
        self.assertTrue(plan["proxy_mode"])
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(len(plan["candidates"]), 1)
        cand = plan["candidates"][0]
        self.assertTrue(cand["proxy_mode"])
        self.assertTrue(any("offline_proxy" in x for x in cand["risk_flags"]))
        self.assertTrue(any("盘后代理" in x for x in cand["reasons"]))
        pool = plan["candidate_pool"]
        self.assertTrue(pool["proxy_mode"])
        self.assertIn("yesterday_by_reason", pool)
        self.assertEqual(pool["passed"], 1)
        self.assertTrue(any("盘后离线模拟口径" in w for w in plan["warnings"]))

    def test_proxy_does_not_leak_into_live_filters(self):
        rules = _rules()
        # 开盘高开 7% 超过上限，盘后代理和实时都应拒绝
        plan = auction_momentum.run(
            [_snap(open=10.7)], trade_date="2026-12-28", as_of="2026-12-28T23:45:00+08:00",
            rules=rules, daily_bars={"sh600001": _bars(limit_up=True)},
            universe_meta={"sh600001": _meta()},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            requested_count=1, session_phase="offline_simulation")
        self.assertEqual(plan["candidates"], [])
        self.assertIn("竞价涨幅不符", plan["candidate_pool"]["by_reason"])

    def test_runner_offline_proxy_plan_gets_auto_matched(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acct_file = root / "config" / "accounts.json"
            acct_file.parent.mkdir(parents=True)
            acct_file.write_text(json.dumps({"accounts": [
                {"account_id": "main", "name": "主账户", "available_cash": 10000.0,
                 "reserved_cash": 0.0, "enabled": True}]}), encoding="utf-8")
            plan = runner.run_strategy(
                "auction_momentum", snapshots=[_snap()], trade_date="2026-12-28",
                as_of="2026-12-28T23:45:00+08:00", rules=rules,
                db_path=root / "evo.db",
                daily_bars={"sh600001": _bars(limit_up=True)},
                universe_meta={"sh600001": _meta()},
                symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
                now=datetime(2026, 12, 28, 23, 45, 0, tzinfo=CN),
                requested_count=1, session_phase="offline_simulation",
                base_dir=root, accounts_path=acct_file)
            self.assertEqual(plan["status"], "ok")
            self.assertTrue(plan["proxy_mode"])
            self.assertTrue(plan["matching"]["auto"])
            self.assertGreater(plan["matching"]["total_matched_amount"], 0)
            self.assertFalse(plan["matching"]["over_match"])
            am = plan["account_matches"][0]
            self.assertEqual(am["account_id"], "main")
            self.assertEqual(am["matched_count"], 1)
            self.assertGreaterEqual(am["orders"][0]["suggested_qty"], 100)
            self.assertEqual(am["orders"][0]["suggested_qty"] % 100, 0)
            self.assertTrue(any("offline_proxy" in x for x in am["orders"][0]["risk_flags"]))
            saved = schema.load_latest_plan("auction_momentum", root)
            self.assertEqual(saved["matching"]["total_matched_amount"],
                             plan["matching"]["total_matched_amount"])

    def test_daemon_auction_schedule_after_call_auction_end(self):
        self.assertEqual(strategy_daemon.SCHEDULE["auction_momentum"], (9, 25, 5))
        before = datetime(2026, 12, 28, 9, 24, 50, tzinfo=CN)
        at = datetime(2026, 12, 28, 9, 25, 5, tzinfo=CN)
        later = datetime(2026, 12, 28, 9, 27, 6, tzinfo=CN)
        self.assertFalse(strategy_daemon._due_slot("auction_momentum", before))
        self.assertTrue(strategy_daemon._due_slot("auction_momentum", at))
        self.assertFalse(strategy_daemon._due_slot("auction_momentum", later))


if __name__ == "__main__":
    unittest.main()
