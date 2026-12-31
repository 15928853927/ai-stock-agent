"""test_p24_pending_reservation.py — pending 委托资金/仓位预占与并发持仓冲突修复。"""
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


def _write_accounts(tmp: Path, cash: float = 10000.0) -> Path:
    p = tmp / "config" / "accounts.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"accounts": [
        {"account_id": "main", "name": "main", "available_cash": cash, "reserved_cash": 0.0, "enabled": True}
    ]}, ensure_ascii=False), encoding="utf-8")
    return p


def _write_paper_state(tmp: Path, *, positions: dict | None = None, orders: dict | None = None) -> None:
    p = tmp / "data" / "state" / "paper_account.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "account_id": "main", "positions": positions or {}, "orders": orders or {},
    }, ensure_ascii=False), encoding="utf-8")


def _pending_order(oid: str, sid: str, signal_date: str, code: str, name: str,
                   qty: int, price: float) -> dict:
    return {"order_id": oid, "strategy_id": sid, "signal_date": signal_date,
            "code": code, "name": name, "qty": qty, "reference_price": price,
            "status": "pending"}


class TestPendingReservation(unittest.TestCase):
    def test_matcher_reserves_prior_pending_orders(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_accounts(tmp)
            _write_paper_state(tmp, orders={
                "swing_selector:2026-12-30:sh600571": _pending_order(
                    "swing_selector:2026-12-30:sh600571", "swing_selector", "2026-12-30",
                    "sh600571", "信雅达", 300, 11.63),
                "tail_1430:2026-12-30:sz001330": _pending_order(
                    "tail_1430:2026-12-30:sz001330", "tail_1430", "2026-12-30",
                    "sz001330", "博纳影业", 700, 4.96),
            })
            rules = load_rules()
            plan = {
                "strategy_id": "tail_1430", "trade_date": "2026-12-31", "status": "ok",
                "market_regime": {"phase": "risk_on", "exposure_multiplier": 1.0},
                "candidates": [{"code": "sz002681", "name": "奋达科技", "score": 0.93,
                                "reference_price": 3.99}],
                "matching": {}, "account_matches": [],
            }
            res = matcher.auto_match_plan(plan, rules=rules, base_dir=tmp)
            self.assertEqual(res["matching"]["total_matched_amount"], 0.0)
            m = res["account_matches"][0]
            self.assertTrue(any("最大同时持仓" in w or "最低单笔" in w for w in m["warnings"]))
            self.assertLessEqual(m["matched_amount"], 0.0)

    def test_matcher_reserves_existing_positions_as_occupied(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_accounts(tmp)
            _write_paper_state(tmp, positions={
                "sh600001": {"code": "sh600001", "strategy_id": "swing_selector", "qty": 300,
                             "total_cost": 3400.0},
                "sz002001": {"code": "sz002001", "strategy_id": "tail_1430", "qty": 700,
                             "total_cost": 3400.0},
            })
            rules = load_rules()
            plan = {
                "strategy_id": "swing_selector", "trade_date": "2026-12-31", "status": "ok",
                "market_regime": {"phase": "risk_on", "exposure_multiplier": 1.0},
                "candidates": [{"code": "sz002687", "name": "乔治白", "score": 0.87,
                                "reference_price": 7.05}],
                "matching": {}, "account_matches": [],
            }
            res = matcher.auto_match_plan(plan, rules=rules, base_dir=tmp)
            self.assertEqual(res["matching"]["total_matched_amount"], 0.0)
            self.assertTrue(any("最大同时持仓" in w for w in res["account_matches"][0]["warnings"]))

    def test_paper_reserved_skips_same_day_pending(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_paper_state(tmp, orders={
                "tail_1430:2026-12-31:sz002681": _pending_order(
                    "tail_1430:2026-12-31:sz002681", "tail_1430", "2026-12-31",
                    "sz002681", "奋达科技", 1000, 3.99),
            })
            # 同日 pending 交给 by_date 匹配状态占用，这里不重复预占
            self.assertEqual(matcher._paper_reserved_for_account(tmp, "2026-12-31"), {})
            occ = matcher._paper_reserved_for_account(tmp, "2027-01-05")
            self.assertIn("main", occ)
            self.assertEqual(occ["main"]["count"], 1)
            self.assertGreater(occ["main"]["total"], 3990.0)

    def test_paper_sync_cancels_pending_removed_from_latest_plan(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rules = load_rules()
            cfg = paper_broker._paper_cfg(rules)
            latest_dir = tmp / "data" / "output" / "strategy"
            latest_dir.mkdir(parents=True, exist_ok=True)
            plan = {"strategy_id": "tail_1430", "trade_date": "2026-12-31", "status": "ok",
                    "account_matches": [{"account_id": "main", "orders": []}]}
            (latest_dir / "tail_1430_latest.json").write_text(json.dumps(plan), encoding="utf-8")
            state = paper_broker.load_state(tmp, cfg=cfg)
            state["orders"] = {
                "tail_1430:2026-12-31:sz002681": _pending_order(
                    "tail_1430:2026-12-31:sz002681", "tail_1430", "2026-12-31",
                    "sz002681", "奋达科技", 1000, 3.99),
                "tail_1430:2026-12-30:sz001330": _pending_order(
                    "tail_1430:2026-12-30:sz001330", "tail_1430", "2026-12-30",
                    "sz001330", "博纳影业", 700, 4.96),
            }
            paper_broker.sync_orders_from_plans(tmp, state, cfg, rules)
            self.assertEqual(state["orders"]["tail_1430:2026-12-31:sz002681"]["status"],
                             "cancelled_rebalance")
            # 更早信号日的待执行委托不受最新产物重匹配影响
            self.assertEqual(state["orders"]["tail_1430:2026-12-30:sz001330"]["status"], "pending")

    def test_paper_broker_enforces_max_concurrent_positions(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "data" / "tdx").mkdir(parents=True, exist_ok=True)
            tdx = tmp / "data" / "tdx" / "tdx.db"
            con = sqlite3.connect(tdx)
            con.executescript(
                "CREATE TABLE daily(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL);"
                "CREATE TABLE daily_adj(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL);"
            )
            bars = {"sh600001": 10.0, "sh600002": 10.0, "sh600003": 10.0}
            for code, px in bars.items():
                con.execute("INSERT INTO daily_adj VALUES(?,?,?,?,?,?,100000,1000000)",
                            (code, "2026-01-06", px, px * 1.02, px * 0.98, px * 1.01))
            con.commit()
            con.close()
            orders = [{"code": c, "name": "并发测试" + c[-1], "suggested_qty": 100,
                       "reference_price": 10.0} for c in bars]
            pdir = tmp / "data" / "output" / "strategy" / "history" / "tail_1430"
            pdir.mkdir(parents=True, exist_ok=True)
            plan = {"strategy_id": "tail_1430", "trade_date": "2026-01-05", "status": "ok",
                    "account_matches": [{"account_id": "main", "orders": orders}]}
            (pdir / "2026-01-05.json").write_text(json.dumps(plan), encoding="utf-8")
            rules = {
                "strategy_budget": {"max_concurrent_positions": 2, "min_order_amount": 0},
                "paper_trading": {"enabled": True, "account_id": "main", "initial_cash": 10000.0,
                                  "slippage_pct": 0.0, "commission_rate": 0.00025,
                                  "commission_min": 5.0, "stamp_duty_rate": 0.0005,
                                  "transfer_fee_rate": 0.00001},
                "tail_1430": {"stop_loss_pct": -0.04, "take_profit_pct": 0.08},
            }
            res = paper_broker.run_paper_trading(base_dir=tmp, tdx_db=tdx, rules=rules)
            self.assertTrue(res["changed"])
            state = paper_broker.load_state(tmp, cfg=paper_broker._paper_cfg(rules))
            self.assertEqual(len(state["positions"]), 2)
            statuses = {o["status"] for o in state["orders"].values()}
            self.assertIn("filled", statuses)
            self.assertIn("rejected_max_positions", statuses)


if __name__ == "__main__":
    unittest.main()
