"""
test_p18_execution_skeleton.py — 执行层与交易前风控骨架：
模拟适配器成交/费用/T+1、风控拒绝矩阵、金额与仓位限额、熔断、幂等与审计。
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.execution.engine import ExecutionEngine  # noqa: E402
from src.execution.fees import FeeSchedule  # noqa: E402
from src.execution.models import (  # noqa: E402
    AccountSnapshot, OrderIntent, PositionSnapshot, Quote,
)
from src.execution.risk import PreTradeRiskEngine  # noqa: E402
from src.execution.sim_broker import SimBrokerAdapter  # noqa: E402

RULES = json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _rules(**exec_overrides):
    r = copy.deepcopy(RULES)
    r.setdefault("execution", {}).update(exec_overrides)
    return r


def _intent(code="sh600000", side="buy", qty=300, price=10.0, strategy="swing_selector",
            cid="", name="测试股"):
    return OrderIntent(strategy_id=strategy, code=code, name=name, side=side,
                       qty=qty, price=price, client_order_id=cid)


class TestExecutionSkeleton(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 29, 9, 45)
        self.broker = SimBrokerAdapter(initial_cash=10000.0,
                                       fees=FeeSchedule.from_rules(_rules()))
        self.broker.trade_date = "2026-12-29"
        self.broker.connect()
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8,
                                    age_seconds=1))

    def _engine(self, rules=None, audit=None, now=None):
        rules = rules or _rules()
        clock = (lambda: now) if now else (lambda: self.now)
        return ExecutionEngine(self.broker, PreTradeRiskEngine(rules),
                               audit_path=audit, clock=clock)

    def test_sim_buy_fees_t1_and_sell(self):
        eng = self._engine()
        res = eng.submit(_intent(qty=300, price=10.0, cid="t1-buy"))
        self.assertTrue(res["allowed"], res)
        self.assertEqual(res["status"], "filled")
        order = res["order"]
        self.assertEqual(order["qty"], 300)
        self.assertEqual(order["avg_fill_price"], 10.0)
        fill = order["fills"][0]
        self.assertEqual(fill["amount"], 3000.0)
        self.assertEqual(fill["fees"]["total"], 5.03)  # 最低佣金 5 元 + 过户费 0.03
        self.assertEqual(self.broker.cash, 6994.97)
        pos = self.broker.get_position("sh600000")
        self.assertEqual(pos.qty, 300)
        self.assertEqual(pos.sellable_qty, 0)  # T+1 当日不可卖

        # 当日尝试卖出：风控拒绝 T+1
        rej = eng.submit(_intent(side="sell", qty=100, price=10.0, cid="t1-sell-day1"))
        self.assertFalse(rej["allowed"])
        self.assertIn("t1_not_sellable", rej["reason_codes"])

        # 次一交易日解禁后卖出成功
        self.broker.new_trading_day("2026-12-30")
        self.broker.set_quote(Quote(code="sh600000", last_price=9.5, prev_close=10.0,
                                    age_seconds=1))
        eng2 = self._engine(now=datetime(2026, 12, 30, 9, 45))
        sold = eng2.submit(_intent(side="sell", qty=100, price=9.5, cid="t1-sell-day2"))
        self.assertTrue(sold["allowed"], sold)
        self.assertEqual(sold["status"], "filled")
        sell_fill = sold["order"]["fills"][0]
        self.assertGreater(sell_fill["fees"]["stamp"], 0)
        self.assertEqual(self.broker.get_position("sh600000").qty, 200)
        self.assertEqual(self.broker.get_position("sh600000").sellable_qty, 200)
        self.assertGreater(self.broker.cash, 6994.97)

    def test_risk_rejection_matrix(self):
        # 单笔金额低于经济下限
        r = self._engine().submit(_intent(qty=100, price=10.0))
        self.assertFalse(r["allowed"])
        self.assertIn("order_amount_too_small", r["reason_codes"])

        # 非整手
        r = self._engine().submit(_intent(qty=250, price=10.0))
        self.assertFalse(r["allowed"])
        self.assertIn("invalid_lot_size", r["reason_codes"])

        # 价格档位不正确
        r = self._engine().submit(_intent(qty=300, price=10.005))
        self.assertFalse(r["allowed"])
        self.assertIn("invalid_price_tick", r["reason_codes"])

        # 价格偏离超过 3%
        r = self._engine().submit(_intent(qty=300, price=10.5))
        self.assertFalse(r["allowed"])
        self.assertIn("price_deviation_exceeded", r["reason_codes"])

        # 行情过期
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8,
                                    age_seconds=30))
        r = self._engine().submit(_intent(qty=300, price=10.0))
        self.assertFalse(r["allowed"])
        self.assertIn("quote_stale", r["reason_codes"])
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8,
                                    age_seconds=1))

        # 非策略买入窗口（尾盘策略在 09:45 不允许买）
        r = self._engine().submit(_intent(qty=300, price=10.0, strategy="tail_1430"))
        self.assertFalse(r["allowed"])
        self.assertIn("outside_buy_window", r["reason_codes"])

        # ST 禁止
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8,
                                    is_st=True, age_seconds=1))
        r = self._engine().submit(_intent(qty=300, price=10.0))
        self.assertFalse(r["allowed"])
        self.assertIn("st_forbidden", r["reason_codes"])
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8,
                                    age_seconds=1))

        # 禁买板块（北交所）
        self.broker.set_quote(Quote(code="bj430047", last_price=10.0, prev_close=9.8,
                                    age_seconds=1))
        r = self._engine().submit(_intent(code="bj430047", qty=300, price=10.0))
        self.assertFalse(r["allowed"])
        self.assertIn("board_forbidden", r["reason_codes"])

        # 涨停不可买 & 超涨停价
        self.broker.set_quote(Quote(code="sh600000", last_price=11.0, prev_close=10.0,
                                    is_limit_up=True, age_seconds=1))
        r = self._engine().submit(_intent(qty=300, price=11.0))
        self.assertFalse(r["allowed"])
        self.assertIn("limit_up_unfillable", r["reason_codes"])
        self.broker.set_quote(Quote(code="sh600000", last_price=10.9, prev_close=10.0,
                                    age_seconds=1))
        r = self._engine().submit(_intent(qty=300, price=11.01))
        self.assertFalse(r["allowed"])
        self.assertIn("above_limit_up", r["reason_codes"])

    def test_cash_single_strategy_total_limits_and_loss_breaker(self):
        # 单资金不足
        broker = SimBrokerAdapter(initial_cash=1000.0, fees=FeeSchedule.from_rules(_rules()))
        broker.connect()
        broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        risk = PreTradeRiskEngine(_rules(max_single_position_pct=0.99,
                                         max_strategy_pct={"swing_selector": 0.99}))
        d = risk.validate(_intent(qty=300, price=10.0),
                          account=broker.get_account(), positions=broker.get_positions(),
                          quote=broker.get_quote("sh600000"), now=self.now)
        self.assertFalse(d.allowed)
        self.assertIn("insufficient_cash", d.reason_codes)

        # 单票集中度 >35%：账户 100000，买 40000
        broker2 = SimBrokerAdapter(initial_cash=100000.0, fees=FeeSchedule.from_rules(_rules()))
        broker2.connect()
        broker2.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        risk2 = PreTradeRiskEngine(_rules(max_single_order_amount=100000.0))
        d = risk2.validate(_intent(qty=4000, price=10.0),
                           account=broker2.get_account(), positions=broker2.get_positions(),
                           quote=broker2.get_quote("sh600000"), now=self.now)
        self.assertFalse(d.allowed)
        self.assertIn("single_position_exceeded", d.reason_codes)

        # 总敞口超限：已有 7000 市值 + 买入 3000 > 80%
        acct = AccountSnapshot(account_id="main", cash=3000.0, equity=10000.0, positions_value=7000.0)
        pos = {"sh600000": PositionSnapshot(code="sh600000", qty=700, sellable_qty=700,
                                            avg_cost=10.0, last_price=10.0, strategy_id="swing_selector")}
        risk3 = PreTradeRiskEngine(_rules(max_single_position_pct=1.0,
                                          max_strategy_pct={"swing_selector": 1.0}))
        d = risk3.validate(_intent(qty=300, price=10.0), account=acct, positions=pos,
                           quote=self.broker.get_quote("sh600000"), now=self.now)
        self.assertFalse(d.allowed)
        self.assertIn("total_exposure_exceeded", d.reason_codes)

        # 策略敞口超限：同策略已有 2000 + 3000 > 30%
        acct2 = AccountSnapshot(account_id="main", cash=8000.0, equity=10000.0, positions_value=2000.0)
        pos2 = {"sh600000": PositionSnapshot(code="sh600000", qty=200, sellable_qty=200,
                                             avg_cost=10.0, last_price=10.0, strategy_id="swing_selector")}
        risk4 = PreTradeRiskEngine(_rules(max_single_position_pct=1.0))
        d = risk4.validate(_intent(qty=300, price=10.0), account=acct2, positions=pos2,
                           quote=self.broker.get_quote("sh600000"), now=self.now)
        self.assertFalse(d.allowed)
        self.assertIn("strategy_exposure_exceeded", d.reason_codes)

        # 日亏损/回撤熔断：禁止买入，但允许卖出降风险
        acct3 = AccountSnapshot(account_id="main", cash=10000.0, equity=10000.0,
                                positions_value=2000.0, day_pnl_pct=-0.04,
                                drawdown_pct=0.02)
        pos3 = {"sh600000": PositionSnapshot(code="sh600000", qty=200, sellable_qty=200,
                                             avg_cost=10.0, last_price=10.0, strategy_id="swing_selector")}
        d_buy = risk4.validate(_intent(qty=300, price=10.0), account=acct3, positions=pos3,
                               quote=self.broker.get_quote("sh600000"), now=self.now)
        self.assertFalse(d_buy.allowed)
        self.assertIn("daily_loss_or_drawdown_breaker", d_buy.reason_codes)
        d_sell = risk4.validate(_intent(side="sell", qty=200, price=10.0), account=acct3,
                                positions=pos3, quote=self.broker.get_quote("sh600000"),
                                now=self.now)
        self.assertTrue(d_sell.allowed, d_sell.reasons)

    def test_kill_switch_idempotency_and_audit(self):
        with tempfile.TemporaryDirectory() as td:
            audit = Path(td) / "audit.jsonl"
            eng = self._engine(audit=audit)
            # 幂等：同一 client_order_id 重复提交只成交一次、只扣一次款
            r1 = eng.submit(_intent(qty=300, price=10.0, cid="idem-1"))
            r2 = eng.submit(_intent(qty=300, price=10.0, cid="idem-1"))
            self.assertTrue(r1["allowed"])
            self.assertTrue(r2.get("idempotent"))
            self.assertEqual(len(self.broker.list_orders()), 1)
            self.assertEqual(self.broker.get_position("sh600000").qty, 300)
            self.assertEqual(self.broker.cash, 6994.97)

            # 人工急停拒绝所有新单
            eng.halt("manual_test")
            r3 = eng.submit(_intent(qty=300, price=10.0, cid="after-halt"))
            self.assertFalse(r3["allowed"])
            self.assertIn("kill_switch_active", r3["reason_codes"])
            eng.resume()
            r4 = eng.submit(_intent(qty=100, price=10.0, cid="after-resume-small"))
            self.assertFalse(r4["allowed"])
            self.assertIn("order_amount_too_small", r4["reason_codes"])

            lines = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines()]
            events = [x["event"] for x in lines]
            self.assertIn("order_submitted", events)
            self.assertIn("order_risk_rejected", events)

    def test_working_order_cancel_and_broker_safety(self):
        eng = self._engine(rules=_rules(max_price_deviation_pct=0.10))
        # 限价 9.5 低于现价 10，买单挂起不成交
        r = eng.submit(_intent(qty=300, price=9.5, cid="working-1"))
        self.assertTrue(r["allowed"])
        self.assertEqual(r["status"], "working")
        self.assertEqual(self.broker.get_position("sh600000"), None)
        cancelled = eng.cancel("working-1")
        self.assertIsNotNone(cancelled)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(self.broker.cash, 10000.0)

        # 模拟适配器自身也拒绝超卖/T+1（风控之外的第二道防线）
        q = self.broker.get_quote("sh600000")
        ord_ = self.broker.place_order(OrderIntent(strategy_id="swing_selector", code="sh600000",
                                                    side="sell", qty=100, price=10.0,
                                                    client_order_id="direct-sell"))
        self.assertEqual(ord_.status, "rejected")
        self.assertEqual(ord_.reject_reason, "position_insufficient")
        self.assertEqual(q.last_price, 10.0)


if __name__ == "__main__":
    unittest.main()
