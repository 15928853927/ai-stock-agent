"""
test_p17_paper_broker.py — 纸面自动交易闭环：模拟成交、费用、T+1、退出规则、净值和幂等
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

from src.strategy import paper_broker  # noqa: E402


def _rules():
    return {
        "paper_trading": {
            "enabled": True, "account_id": "main", "initial_cash": 10000.0,
            "slippage_pct": 0.0, "commission_rate": 0.00025, "commission_min": 5.0,
            "stamp_duty_rate": 0.0005, "transfer_fee_rate": 0.00001,
            "max_hold_days": {"tail_1430": 2},
            "default_stop_loss_pct": -0.05, "default_take_profit_pct": 0.10,
        },
        "tail_1430": {"stop_loss_pct": -0.04, "take_profit_pct": 0.08},
        "auction_momentum": {"stop_loss_pct": -0.05, "take_profit_max_pct": 0.15},
        "swing_selector": {"stop_loss_pct": -0.07, "take_profit_pct": 0.15, "max_hold_days": 20},
    }


def _make_env(tmp: Path, orders: list[dict], bars: dict[str, list[tuple]],
               strategy_id: str = "tail_1430", trade_date: str = "2026-01-05",
               plan_proxy: bool = False, plan_status: str = "ok"):
    root = tmp
    (root / "data" / "tdx").mkdir(parents=True, exist_ok=True)
    tdx = root / "data" / "tdx" / "tdx.db"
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
    plan_dir = root / "data" / "output" / "strategy" / "history" / strategy_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    plan = {
        "schema_version": "1.0", "strategy_id": strategy_id, "trade_date": trade_date,
        "as_of": f"{trade_date}T15:00:00+08:00", "status": plan_status,
        "proxy_mode": plan_proxy,
        "account_matches": [{"account_id": "main", "orders": orders}],
    }
    (plan_dir / f"{trade_date}.json").write_text(json.dumps(plan), encoding="utf-8")
    return tdx


class TestPaperBroker(unittest.TestCase):
    def test_buy_next_open_fees_nav_t1_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tdx = _make_env(
                tmp, [{"code": "sh600001", "name": "测试一", "suggested_qty": 100, "reference_price": 10.0}],
                {"sh600001": [("2026-01-06", 10.0, 10.2, 9.8, 10.1),
                               ("2026-01-07", 10.3, 10.5, 10.2, 10.4)]},
            )
            res = paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=_rules())
            self.assertTrue(res["changed"])
            self.assertEqual(res["orders_added"], 1)
            self.assertEqual(len(res["fills_total"]), 1) if isinstance(res["fills_total"], list) else self.assertEqual(res["fills_total"], 1)
            state = paper_broker.load_state(tmp, cfg=paper_broker._paper_cfg(_rules()))
            buy = state["fills"][0]
            self.assertEqual(buy["trade_date"], "2026-01-06")
            self.assertEqual(buy["side"], "buy")
            self.assertEqual(buy["price"], 10.0)
            # 1000 元：佣金 5 元（最低）+ 过户费 0.01 = 5.01
            self.assertEqual(buy["fees"]["total"], 5.01)
            self.assertEqual(buy["total_cost"], 1005.01)
            self.assertEqual(state["cash"], 8994.99)
            self.assertEqual(len(state["positions"]), 1)
            self.assertEqual(state["positions"]["sh600001"]["entry_date"], "2026-01-06")
            # 12-29 买入当日不能卖出（T+1），到 01-07 仍为持有（未触发止损/止盈且未到最长持有）
            self.assertEqual(len(state["closed_trades"]), 0)
            self.assertEqual(len(state["positions"]), 1)
            self.assertEqual(len(state["nav_history"]), 2)
            self.assertAlmostEqual(state["nav_history"][0]["nav"], (8994.99 + 1010.0) / 10000.0, places=6)
            self.assertAlmostEqual(state["nav_history"][1]["nav"], (8994.99 + 1040.0) / 10000.0, places=6)
            # 幂等重跑
            res2 = paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=_rules())
            self.assertFalse(res2["changed"])
            self.assertEqual(len(state["fills"]), 1)
            self.assertEqual(len(state["nav_history"]), 2)

    def test_stop_loss_take_profit_and_max_hold_exits(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            orders = [
                {"code": "sh600001", "name": "止损股", "suggested_qty": 100, "reference_price": 10.0},
                {"code": "sh600002", "name": "持有股", "suggested_qty": 100, "reference_price": 10.0},
                {"code": "sz000003", "name": "止盈股", "suggested_qty": 100, "reference_price": 10.0},
            ]
            bars = {
                "sh600001": [("2026-01-06", 10.0, 10.2, 9.8, 10.1),
                              ("2026-01-07", 9.5, 9.6, 9.4, 9.5)],          # 开盘跌破 -4% 止损价 9.6
                "sh600002": [("2026-01-06", 10.0, 10.2, 9.8, 10.1),
                              ("2026-01-07", 10.0, 10.2, 9.9, 10.1),
                              ("2026-01-08", 10.0, 10.2, 9.9, 10.05)],        # 最长持有 2 日收盘退出
                "sz000003": [("2026-01-06", 10.0, 10.2, 9.8, 10.1),
                              ("2026-01-07", 10.9, 11.2, 10.8, 11.0)],        # 开盘 >= +8% 止盈价 10.8
            }
            tdx = _make_env(tmp, orders, bars, strategy_id="tail_1430")
            paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=_rules())
            state = paper_broker.load_state(tmp, cfg=paper_broker._paper_cfg(_rules()))
            closed = {t["code"]: t for t in state["closed_trades"]}
            self.assertIn("sh600001", closed)
            self.assertIn("sz000003", closed)
            self.assertIn("sh600002", closed)
            self.assertEqual(closed["sh600001"]["exit_reason"], "stop_loss_gap")
            self.assertEqual(closed["sz000003"]["exit_reason"], "take_profit_gap")
            self.assertEqual(closed["sh600002"]["exit_reason"], "max_hold_days")
            self.assertAlmostEqual(closed["sh600001"]["exit_price"], 9.5, places=2)
            self.assertAlmostEqual(closed["sz000003"]["exit_price"], 10.9, places=2)
            self.assertAlmostEqual(closed["sh600002"]["exit_price"], 10.05, places=2)
            self.assertLess(closed["sh600001"]["realized_pnl"], 0)
            self.assertGreater(closed["sz000003"]["realized_pnl"], 0)
            self.assertEqual(state["positions"], {})
            self.assertTrue(all(o["status"] == "filled" for o in state["orders"].values()))
            # 卖出费用含印花税
            sell_fills = [f for f in state["fills"] if f["side"] == "sell"]
            self.assertEqual(len(sell_fills), 3)
            for f in sell_fills:
                self.assertGreater(f["fees"]["stamp"], 0)
            self.assertAlmostEqual(sum(t["realized_pnl"] for t in state["closed_trades"]),
                                   state["summary"]["realized_pnl"], places=2)

    def test_suspended_insufficient_cash_and_proxy_flag(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            orders = [
                {"code": "sh600001", "name": "资金不足", "suggested_qty": 1000, "reference_price": 10.0},
                {"code": "sh600002", "name": "停牌股", "suggested_qty": 100, "reference_price": 10.0},
            ]
            bars = {
                "sh600001": [("2026-01-06", 10.0, 10.2, 9.8, 10.1), ("2026-01-07", 10.1, 10.2, 10.0, 10.1)],
                # sh600002 在 01-06 无行情（停牌）
            }
            tdx = _make_env(tmp, orders, bars, strategy_id="tail_1430", plan_proxy=True)
            paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=_rules())
            state = paper_broker.load_state(tmp, cfg=paper_broker._paper_cfg(_rules()))
            self.assertEqual(state["orders"]["tail_1430:2026-01-05:sh600001"]["status"], "rejected_insufficient_cash")
            self.assertEqual(state["orders"]["tail_1430:2026-01-05:sh600002"]["status"], "cancelled_no_market_data")
            self.assertEqual(state["positions"], {})
            self.assertEqual(state["cash"], 10000.0)
            self.assertEqual(state["fills"], [])

    def test_auto_run_idempotent_and_api_payload(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tdx = _make_env(tmp, [{"code": "sh600001", "name": "测试", "suggested_qty": 100, "reference_price": 10.0}],
                            {"sh600001": [("2026-01-06", 10.0, 10.2, 9.8, 10.1)]})
            r1 = paper_broker.auto_run(base_dir=tmp, tdx_db=tdx, rules=_rules())
            self.assertTrue(r1["changed"])
            r2 = paper_broker.auto_run(base_dir=tmp, tdx_db=tdx, rules=_rules())
            self.assertFalse(r2["changed"])
            self.assertEqual(r2["fills_total"], 1)
            payload = paper_broker.paper_api_payload(base_dir=tmp)
            self.assertTrue(payload["paper_only"])
            self.assertEqual(payload["summary"]["open_positions"], 1)
            self.assertEqual(len(payload["nav_history"]), 1)
            self.assertEqual(payload["positions"][0]["code"], "sh600001")


if __name__ == "__main__":
    unittest.main()
