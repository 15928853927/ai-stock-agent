"""
test_p23_small_capital_concentration.py — 小资金集中持仓、最低单笔 3000 元与尾盘影子对照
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

from src.strategy import matcher, paper_broker  # noqa: E402
from src.strategy.features import load_rules  # noqa: E402


def _acct(aid: str, cash: float) -> dict:
    return {"account_id": aid, "name": aid, "available_cash": cash,
            "reserved_cash": 0.0, "enabled": True}


class TestConcentrationAndMinTicket(unittest.TestCase):
    def test_matcher_min_ticket_and_single_tail_position(self):
        rules = load_rules()
        cands = [
            {"code": "sz001330", "name": "博纳影业", "score": 0.9127, "reference_price": 4.96},
            {"code": "sh600335", "name": "国机汽车", "score": 0.8852, "reference_price": 5.84},
        ]
        m = matcher.match_candidates_to_accounts(
            cands, [_acct("main", 10000)], rules, "tail_1430", market_multiplier=0.7)[0]
        # 单策略最多保留 1 只最高分（博纳），金额≥3000；不再拆两只碎单
        self.assertEqual(m["matched_count"], 1)
        o = m["orders"][0]
        self.assertEqual(o["code"], "sz001330")
        self.assertEqual(o["suggested_qty"], 700)
        self.assertAlmostEqual(o["suggested_amount"], 3472.0, places=2)
        self.assertGreaterEqual(o["suggested_amount"], rules["strategy_budget"]["min_order_amount"])

    def test_matcher_cannot_afford_min_ticket_returns_no_trade(self):
        rules = load_rules()
        cands = [{"code": "sz001330", "name": "博纳影业", "score": 0.9, "reference_price": 4.96}]
        # 5000 元账户，单票上限 2000 元低于最低单笔 3000 → 不交易
        m = matcher.match_candidates_to_accounts(cands, [_acct("small", 5000)],
                                                 rules, "tail_1430")[0]
        self.assertEqual(m["matched_amount"], 0.0)
        self.assertEqual(m["orders"], [])
        self.assertTrue(any("最低单笔" in w for w in m["warnings"]))

    def test_global_max_concurrent_positions_two(self):
        rules = load_rules()
        cands = [{"code": "sh600571", "name": "信雅达", "score": 0.9, "reference_price": 11.63}]
        m = matcher.match_candidates_to_accounts(
            cands, [_acct("main", 10000)], rules, "swing_selector",
            occupied_by_account={"main": {"total": 8000.0, "intraday": 0.0, "count": 2}})[0]
        self.assertEqual(m["matched_amount"], 0.0)
        self.assertTrue(any("最大同时持仓" in w for w in m["warnings"]))


def _rules_with_budget():
    rules = load_rules()
    return rules


def _make_env(tmp: Path, orders: list[dict], bars: dict[str, list[tuple]]):
    (tmp / "data" / "tdx").mkdir(parents=True, exist_ok=True)
    tdx = tmp / "data" / "tdx" / "tdx.db"
    con = sqlite3.connect(tdx)
    con.executescript(
        "CREATE TABLE daily(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL);"
        "CREATE TABLE daily_adj(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL);"
    )
    for code, rows in bars.items():
        for d, o, h, l, c in rows:
            con.execute("INSERT INTO daily_adj VALUES(?,?,?,?,?,?,100000,1000000)", (code, d, o, h, l, c))
    con.commit()
    con.close()
    pdir = tmp / "data" / "output" / "strategy" / "history" / "tail_1430"
    pdir.mkdir(parents=True, exist_ok=True)
    plan = {"schema_version": "1.0", "strategy_id": "tail_1430", "trade_date": "2026-01-05",
            "as_of": "2026-01-05T14:30:00+08:00", "status": "ok", "proxy_mode": False,
            "account_matches": [{"account_id": "main", "orders": orders}]}
    (pdir / "2026-01-05.json").write_text(json.dumps(plan), encoding="utf-8")
    return tdx


class TestPaperMinTicketAndShadow(unittest.TestCase):
    def test_paper_broker_skips_below_min_ticket_plan_orders(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rules = _rules_with_budget()
            # 100 股×4.96=496 元碎单应被过滤；700 股×4.96=3472 元保留
            orders = [
                {"code": "sh600001", "name": "碎单股", "suggested_qty": 100, "reference_price": 4.96},
                {"code": "sz001330", "name": "博纳影业", "suggested_qty": 700, "reference_price": 4.96},
            ]
            tdx = _make_env(tmp, orders, {
                "sh600001": [("2026-01-06", 4.96, 5.0, 4.9, 4.98)],
                "sz001330": [("2026-01-06", 4.96, 5.0, 4.9, 4.98)]})
            res = paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=rules)
            self.assertEqual(res["orders_added"], 1)
            state = paper_broker.load_state(tmp, cfg=paper_broker._paper_cfg(rules))
            pending_or_filled = list(state["orders"].values())
            self.assertEqual(len(pending_or_filled), 1)
            self.assertEqual(pending_or_filled[0]["qty"], 700)

    def test_tail_shadow_variants_compare_close_vs_intraday_stops(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rules = _rules_with_budget()
            orders = [{"code": "sh600001", "name": "尾盘股", "suggested_qty": 400, "reference_price": 10.0}]
            bars = {"sh600001": [
                ("2026-01-06", 10.0, 10.2, 9.9, 10.1),
                # 盘中最低 -5%（触发原 -4% 盘中止损），但收盘回到 9.9（未触发收盘止损）
                ("2026-01-07", 10.0, 10.1, 9.5, 9.9),
                ("2026-01-08", 9.9, 10.0, 9.8, 9.85),
            ]}
            tdx = _make_env(tmp, orders, bars)
            paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=rules)
            state = paper_broker.load_state(tmp, cfg=paper_broker._paper_cfg(rules))
            # 真实账本按原规则盘中止损
            self.assertEqual(len(state["closed_trades"]), 1)
            self.assertEqual(state["closed_trades"][0]["exit_reason"], "stop_loss")
            shadow = state["shadow_closed_trades"]
            by_var = {}
            for t in shadow:
                by_var.setdefault(t["variant"], []).append(t)
            self.assertEqual(set(by_var.keys()), {"close_stop_4", "intraday_stop_6", "close_stop_6"})
            # 收盘止损/宽止损变体当天不因盘中下影线被扫出，最终持有到期
            self.assertEqual(by_var["close_stop_4"][0]["exit_reason"], "max_hold_days")
            self.assertEqual(by_var["close_stop_4"][0]["exit_date"], "2026-01-08")
            self.assertEqual(by_var["intraday_stop_6"][0]["exit_reason"], "max_hold_days")
            self.assertEqual(state["summary"]["tail_shadow"]["closed"], 3)
            report = (tmp / "data" / "research" / "paper_trading_report.md").read_text(encoding="utf-8")
            self.assertIn("尾盘止损规则影子对照", report)


if __name__ == "__main__":
    unittest.main()
