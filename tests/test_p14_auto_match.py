"""
test_p14_auto_match.py — 账户级自动资金匹配（实际可用资金/多账户/防超配/自动重匹配）
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import matcher, runner, schema  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _cands() -> list[dict]:
    return [
        {"code": "sh600001", "name": "高分股", "score": 0.90,
         "reference_price": 10.0, "reasons": ["测试"], "risk_flags": ["paper_only"]},
        {"code": "sh600002", "name": "次优股", "score": 0.80,
         "reference_price": 8.0, "reasons": ["测试"], "risk_flags": ["paper_only"]},
        {"code": "sh600003", "name": "低价股", "score": 0.70,
         "reference_price": 5.0, "reasons": ["测试"], "risk_flags": ["paper_only"]},
    ]


def _acct(aid: str, cash: float, **kw) -> dict:
    row = {"account_id": aid, "name": f"账户{aid}", "available_cash": cash,
           "reserved_cash": 0.0, "enabled": True}
    row.update(kw)
    return row


def _tail_snap():
    return {"code": "sh600001", "name": "尾盘股份", "price": 10.5, "pre_close": 10.0,
            "open": 10.0, "high": 10.6, "low": 9.9, "volume": 300_000_000.0,
            "amount": 315_000_000.0, "turnover": 0.05, "float_mv": 5_500_000_000.0,
            "change_pct": 0.05, "vwap": 10.2, "volume_ratio": 1.8, "is_st": False,
            "timestamp": "2026-12-28T14:30:00+08:00"}


def _tail_bars():
    return {"sh600001": [
        {"trade_date": "2026-12-23", "open": 9.0, "high": 9.4, "low": 8.9, "close": 9.2,
         "pre_close": 9.0, "pct_chg": 2.2, "volume": 150_000_000.0, "amount": 150_000_000.0},
        {"trade_date": "2026-12-24", "open": 9.25, "high": 9.6, "low": 9.1, "close": 9.4,
         "pre_close": 9.2, "pct_chg": 2.2, "volume": 160_000_000.0, "amount": 160_000_000.0},
        {"trade_date": "2026-12-25", "open": 9.45, "high": 9.8, "low": 9.4, "close": 9.75,
         "pre_close": 9.4, "pct_chg": 3.7, "volume": 170_000_000.0, "amount": 170_000_000.0},
    ]}


class TestMatchingAlgorithm(unittest.TestCase):
    def test_various_fund_sizes_no_overmatch_and_no_underfill(self):
        rules = _rules()
        cands = _cands()
        min_lot_price = 5.0 * 100
        for cash in (0, 500, 1000, 3000, 10000, 20000, 100000, 1000000):
            accts = [_acct("main", cash)]
            m = matcher.match_candidates_to_accounts(cands, accts, rules, "swing_selector",
                                                     market_multiplier=1.0)[0]
            cap = m["strategy_cap_amount"]
            self.assertLessEqual(cap, cash + 0.01, msg=f"cash={cash}")
            self.assertLessEqual(m["matched_amount"], cap + 0.01, msg=f"cash={cash}")
            self.assertLessEqual(m["matched_amount"], cash + 0.01, msg=f"cash={cash}")
            self.assertGreaterEqual(m["matched_amount"], 0.0)
            self.assertEqual(m["matched_count"], len(m["orders"]))
            self.assertLessEqual(m["matched_count"], 2)
            codes = [o["code"] for o in m["orders"]]
            self.assertEqual(len(codes), len(set(codes)))
            side_cap = rules["strategy_budget"]["swing_selector"]["single_stock_cap"]
            min_ticket = rules["strategy_budget"]["min_order_amount"]
            for o in m["orders"]:
                self.assertGreaterEqual(o["suggested_qty"], 100)
                self.assertEqual(o["suggested_qty"] % 100, 0)
                self.assertLessEqual(o["suggested_amount"], cash * side_cap + 0.01)
                self.assertGreaterEqual(o["suggested_amount"], min_ticket - 0.01)
                self.assertAlmostEqual(o["suggested_amount"],
                                       o["suggested_qty"] * o["reference_price"], places=2)
            # 单票上限金额 >= 最低单笔 3000 才能成交；1 万账户下可正常匹配
            if cash >= 10000:
                self.assertGreater(m["matched_amount"], 0)
            # 若存在未用完的较大残差，说明已触及单票上限（集中单仓）
            residual = cap - m["matched_amount"]
            if residual > min_lot_price + 0.01 and m["matched_amount"] > 0:
                self.assertTrue(any(abs(o["suggested_amount"] - min(cash * side_cap, cap)) < 0.01
                                    for o in m["orders"]),
                                msg=f"cash={cash} residual={residual} orders={m['orders']}")

    def test_small_account_boundary(self):
        rules = _rules()
        # 小账户：单票上限金额低于最低单笔 3000 元 → 不生成碎单
        for cash in (500, 1000, 3000):
            m = matcher.match_candidates_to_accounts([_cands()[2]], [_acct("small", cash)],
                                                     rules, "swing_selector")[0]
            self.assertEqual(m["matched_amount"], 0.0)
            self.assertEqual(m["orders"], [])
            self.assertTrue(m["warnings"])
        # 1 万元账户：匹配为集中单仓（约单票上限 4000 元，500 股低价股 2500 不达标时取 800 股 4000 元）
        m3 = matcher.match_candidates_to_accounts([_cands()[2]], [_acct("mid", 10000)],
                                                  rules, "swing_selector")[0]
        self.assertEqual(m3["matched_amount"], 4000.0)
        self.assertEqual(m3["orders"][0]["suggested_qty"], 800)

    def test_multi_account_fairness_and_proportionality(self):
        rules = _rules()
        accts = [_acct("a", 5000), _acct("b", 5000), _acct("c", 20000),
                 _acct("off", 99999, enabled=False), _acct("reduced", 5000, reserved_cash=3000)]
        matches = matcher.match_candidates_to_accounts(_cands(), accts, rules, "swing_selector")
        by_id = {m["account_id"]: m for m in matches}
        self.assertEqual(set(by_id.keys()), {"a", "b", "c", "reduced"})
        # 等资金账户结果一致（公平性）
        self.assertEqual(by_id["a"]["strategy_cap_amount"], by_id["b"]["strategy_cap_amount"])
        self.assertEqual(by_id["a"]["matched_amount"], by_id["b"]["matched_amount"])
        self.assertEqual(
            [(o["code"], o["suggested_qty"]) for o in by_id["a"]["orders"]],
            [(o["code"], o["suggested_qty"]) for o in by_id["b"]["orders"]])
        # 资金规模越大，策略额度按比例提高；小额账户达不到最低单笔 3000 元则不成交
        self.assertEqual(by_id["a"]["strategy_cap_amount"], 2500.0)
        self.assertEqual(by_id["c"]["strategy_cap_amount"], 10000.0)
        self.assertEqual(by_id["a"]["matched_amount"], 0.0)
        self.assertEqual(by_id["c"]["matched_amount"], 8000.0)
        self.assertLessEqual(by_id["c"]["matched_amount"], 10000.0)
        # 保留资金直接减少总仓可用额度（0.8*5000 - 3000 = 1000），不足最低单笔不交易
        self.assertLessEqual(by_id["reduced"]["matched_amount"], by_id["a"]["matched_amount"])
        self.assertLessEqual(by_id["reduced"]["usable_cash"], 2000.0 + 0.01)
        self.assertLessEqual(by_id["reduced"]["matched_amount"], 5000 * 0.8 - 3000 + 0.01)

    def test_invalid_and_disabled_inputs(self):
        rules = _rules()
        self.assertEqual(matcher.match_candidates_to_accounts(_cands(), [], rules, "tail_1430"), [])
        bad = [{"code": "sh600001", "score": 0.9, "reference_price": 0},
               {"code": "sh600001", "score": 0.9, "reference_price": -1},
               {"code": "", "score": 0.9, "reference_price": 10}]
        m = matcher.match_candidates_to_accounts(bad, [_acct("a", 10000)], rules, "tail_1430")
        self.assertEqual(m[0]["matched_amount"], 0.0)
        # 重复代码只保留最高分
        dup = [{"code": "sh600001", "score": 0.5, "reference_price": 10},
               {"code": "sh600001", "score": 0.9, "reference_price": 10}]
        m2 = matcher.match_candidates_to_accounts(dup, [_acct("a", 10000)], rules, "tail_1430")[0]
        self.assertEqual(m2["matched_count"], 1)

    def test_efficiency_and_determinism(self):
        rules = _rules()
        cands = []
        for i in range(200):
            cands.append({"code": f"sh60{i:04d}", "name": f"股{i}",
                          "score": round(1.0 - i * 0.003, 4),
                          "reference_price": 5.0 + (i % 40) * 0.5,
                          "reasons": [], "risk_flags": ["paper_only"]})
        accts = [_acct(f"a{i}", 5000 + i * 20000) for i in range(10)]
        t0 = time.perf_counter()
        m1 = matcher.match_candidates_to_accounts(cands, accts, rules, "swing_selector")
        m2 = matcher.match_candidates_to_accounts(cands, accts, rules, "swing_selector")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0, msg=f"匹配耗时过高: {elapsed:.3f}s")
        self.assertEqual(m1, m2)
        for m in m1:
            self.assertLessEqual(m["matched_amount"], m["usable_cash"] + 0.01)
            self.assertLessEqual(m["matched_amount"], m["strategy_cap_amount"] + 0.01)
            self.assertLessEqual(m["matched_count"], 2)


class TestAutoMatchPersistenceAndTrigger(unittest.TestCase):
    def _plan(self, sid="tail_1430", trade_date="2026-12-28"):
        return schema.build_plan(
            strategy_id=sid, trade_date=trade_date, as_of="2026-12-28T14:30:00+08:00",
            status="ok", data_quality={"coverage": 1.0},
            market_regime={"label": "risk_on", "exposure_multiplier": 1.0, "veto": False},
            candidates=[])

    def test_cross_strategy_no_overmatch_and_idempotency(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = root / "data" / "state" / "auto_match_state.json"
            acct_file = root / "config" / "accounts.json"
            acct_file.parent.mkdir(parents=True)
            acct_file.write_text(json.dumps({"accounts": [_acct("main", 10000)]}), encoding="utf-8")
            plans = []
            for sid in ("tail_1430", "swing_selector", "auction_momentum"):
                plan = self._plan(sid)
                res = matcher.auto_match_plan(
                    plan, rules=rules, base_dir=root, accounts_path=acct_file, state_path=st,
                    signal_pool=_cands())
                self.assertEqual(res["matching"]["over_match"], False)
                plans.append(res)
            amounts = [r["matching"]["total_matched_amount"] for r in plans]
            # 单策略集中：每笔按单票上限 0.40*10000=4000 匹配，最多 2 个同时持仓
            self.assertEqual(amounts[0], 4000.0)  # tail 4000
            self.assertEqual(amounts[1], 4000.0)  # swing 4000
            self.assertEqual(amounts[2], 0.0)     # 已达全局最多 2 仓，第三策略不再新增
            self.assertLessEqual(sum(amounts), 8000.0 + 0.01)
            self.assertTrue(plans[2]["account_matches"][0]["warnings"])
            # 同一策略幂等重跑：不重复占用，总额不变
            res_again = matcher.auto_match_plan(
                self._plan("tail_1430"), rules=rules, base_dir=root,
                accounts_path=acct_file, state_path=st, signal_pool=_cands())
            self.assertEqual(res_again["matching"]["total_matched_amount"], amounts[0])
            state = json.loads(st.read_text(encoding="utf-8"))
            entries = state["by_date"]["2026-12-28"]
            self.assertEqual(set(entries.keys()), {"tail_1430", "swing_selector"})
            total = sum(v["matched_amount"] for per in entries.values() for v in per.values())
            self.assertLessEqual(total, 8000.0 + 0.01)
            self.assertLessEqual(total, 10000.0)

    def test_stale_plan_clears_reservation(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = root / "data" / "state" / "auto_match_state.json"
            acct_file = root / "config" / "accounts.json"
            acct_file.parent.mkdir(parents=True)
            acct_file.write_text(json.dumps({"accounts": [_acct("main", 10000)]}), encoding="utf-8")
            matcher.auto_match_plan(self._plan("tail_1430"), rules=rules, base_dir=root,
                                    accounts_path=acct_file, state_path=st, signal_pool=_cands())
            degraded = self._plan("tail_1430")
            degraded["status"] = "stale"
            res = matcher.auto_match_plan(degraded, rules=rules, base_dir=root,
                                          accounts_path=acct_file, state_path=st, signal_pool=_cands())
            self.assertEqual(res["matching"]["total_matched_amount"], 0.0)
            self.assertTrue(res["account_matches"][0]["warnings"])
            state = json.loads(st.read_text(encoding="utf-8"))
            self.assertNotIn("tail_1430", ((state.get("by_date") or {}).get("2026-12-28") or {}))

    def test_ensure_auto_match_reacts_to_cash_change_automatically(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acct_file = root / "config" / "accounts.json"
            acct_file.parent.mkdir(parents=True)
            acct_file.write_text(json.dumps({"accounts": [_acct("main", 10000)]}), encoding="utf-8")
            plan = self._plan("swing_selector")
            plan["candidates"] = [dict(_cands()[0], rank=1, suggested_qty=100,
                                       position_weight=0.1)]
            schema.save_plan(plan, base_dir=root)
            r1 = matcher.ensure_auto_match(rules=rules, base_dir=root,
                                           accounts_path=acct_file)
            self.assertTrue(r1["changed"])
            p1 = schema.load_latest_plan("swing_selector", root)
            self.assertIn("matching", p1)
            self.assertTrue(p1["account_matches"])
            amt1 = p1["matching"]["total_matched_amount"]
            self.assertGreater(amt1, 0)
            # 无变化时不重复重写
            r2 = matcher.ensure_auto_match(rules=rules, base_dir=root,
                                           accounts_path=acct_file)
            self.assertFalse(r2["changed"])
            # 修改账户实际可用资金 -> 下一次自动检查即重匹配，无需人工触发
            acct_file.write_text(json.dumps({"accounts": [_acct("main", 4000)]}), encoding="utf-8")
            r3 = matcher.ensure_auto_match(rules=rules, base_dir=root,
                                           accounts_path=acct_file)
            self.assertTrue(r3["changed"])
            p2 = schema.load_latest_plan("swing_selector", root)
            amt2 = p2["matching"]["total_matched_amount"]
            self.assertLess(amt2, amt1)
            self.assertEqual(amt2, 0.0)  # 4000 元账户单票上限 1600 < 最低单笔 3000，不交易
            self.assertLessEqual(amt2, 4000 * 0.5 + 0.01)
            self.assertEqual(p2["matching"]["trigger"], "daemon_accounts_changed")
            # 调高资金到 5 万 -> 自动放大匹配
            acct_file.write_text(json.dumps({"accounts": [_acct("main", 50000)]}), encoding="utf-8")
            r4 = matcher.ensure_auto_match(rules=rules, base_dir=root,
                                           accounts_path=acct_file)
            self.assertTrue(r4["changed"])
            p3 = schema.load_latest_plan("swing_selector", root)
            self.assertGreater(p3["matching"]["total_matched_amount"], amt1)
            self.assertLessEqual(p3["matching"]["total_matched_amount"], 50000 * 0.5 + 0.01)

    def test_runner_triggers_auto_match_on_signal(self):
        rules = _rules()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acct_file = root / "config" / "accounts.json"
            acct_file.parent.mkdir(parents=True)
            acct_file.write_text(json.dumps({"accounts": [
                _acct("small", 2000), _acct("big", 20000)]}), encoding="utf-8")
            plan = runner.run_strategy(
                "tail_1430", snapshots=[_tail_snap()], trade_date="2026-12-28",
                as_of="2026-12-28T14:30:00+08:00", rules=rules, db_path=root / "evo.db",
                daily_bars=_tail_bars(),
                universe_meta={"sh600001": {"name": "尾盘股份", "listed_years": 5.0}},
                symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
                now=datetime(2026, 12, 28, 14, 30, 5, tzinfo=CN), requested_count=1,
                session_phase="offline_simulation", base_dir=root, accounts_path=acct_file)
            self.assertEqual(plan["status"], "ok")
            self.assertTrue(plan["matching"]["auto"])
            self.assertEqual(plan["matching"]["trigger"], "runner_auto_match")
            self.assertFalse(plan["matching"]["over_match"])
            am = {m["account_id"]: m for m in plan["account_matches"]}
            self.assertEqual(set(am.keys()), {"small", "big"})
            self.assertLess(am["small"]["matched_amount"], am["big"]["matched_amount"])
            self.assertLessEqual(am["big"]["matched_amount"], am["big"]["usable_cash"] + 0.01)
            saved = schema.load_latest_plan("tail_1430", root)
            self.assertIn("account_matches", saved)
            state_file = root / "data" / "state" / "auto_match_state.json"
            self.assertTrue(state_file.exists())
            self.assertIn("tail_1430", json.loads(state_file.read_text(encoding="utf-8"))["by_date"]["2026-12-28"])

    def test_frontend_and_api_expose_account_matching(self):
        js = (BASE_DIR / "frontend" / "js" / "strategy_panel.js").read_text(encoding="utf-8")
        self.assertIn("自动资金匹配", js)
        self.assertIn("account_matches", js)
        self.assertIn("实际可用资金", js)
        serve = (BASE_DIR / "frontend" / "serve.py").read_text(encoding="utf-8")
        self.assertIn('"/api/accounts"', serve)
        payload = matcher.accounts_api_payload()
        self.assertTrue(payload["auto_match"])
        self.assertIsInstance(payload["accounts"], list)


if __name__ == "__main__":
    unittest.main()
