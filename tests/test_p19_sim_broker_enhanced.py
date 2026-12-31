"""
test_p19_sim_broker_enhanced.py — 模拟适配器增强：
挂单冻结/释放、部分成交与撮合、卖出已实现盈亏、净值快照、状态持久化与重连。
"""
from __future__ import annotations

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
from src.execution.models import OrderIntent, Quote  # noqa: E402
from src.execution.risk import PreTradeRiskEngine  # noqa: E402
from src.execution.sim_broker import SimBrokerAdapter  # noqa: E402

RULES = json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 12, 29, 9, 45)


def _rules(**overrides):
    r = json.loads(json.dumps(RULES, ensure_ascii=False))
    r.setdefault("execution", {}).update(overrides)
    return r


def _intent(code="sh600000", side="buy", qty=300, price=10.0, cid="", strategy="swing_selector"):
    return OrderIntent(strategy_id=strategy, code=code, name="测试股", side=side,
                       qty=qty, price=price, client_order_id=cid)


class TestSimBrokerEnhanced(unittest.TestCase):
    def setUp(self):
        self.broker = SimBrokerAdapter(initial_cash=10000.0,
                                       fees=FeeSchedule.from_rules(_rules()))
        self.broker.trade_date = "2026-12-28"
        self.broker.connect()
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8,
                                    age_seconds=1))

    def test_working_order_freezes_cash_and_risk_sees_available(self):
        rules = _rules(max_price_deviation_pct=0.10, max_single_position_pct=1.0,
                       max_strategy_pct={"swing_selector": 1.0}, max_single_order_amount=20000.0)
        eng = ExecutionEngine(self.broker, PreTradeRiskEngine(rules), clock=lambda: NOW)
        r = eng.submit(_intent(qty=300, price=9.5, cid="working-freeze"))
        self.assertTrue(r["allowed"], r)
        self.assertEqual(r["status"], "working")
        acct = self.broker.get_account()
        # 冻结：9.5*300 + 佣金 5 + 过户费 0.03 = 2855.03
        self.assertAlmostEqual(acct.frozen_cash, 2855.03, places=2)
        self.assertAlmostEqual(acct.cash, 10000.0, places=2)
        self.assertAlmostEqual(acct.available_cash, 10000.0 - 2855.03, places=2)
        self.assertAlmostEqual(acct.usable_cash, 7144.97, places=2)
        # 风控按可用资金判断：5,880 元可过，7,840 元因冻结后可用不足被拒
        risk = PreTradeRiskEngine(rules)
        d1 = risk.validate(_intent(qty=600, price=9.8), account=acct,
                           positions=self.broker.get_positions(),
                           quote=self.broker.get_quote("sh600000"), now=NOW)
        self.assertTrue(d1.allowed, d1.reasons)
        d2 = risk.validate(_intent(qty=800, price=9.8), account=acct,
                           positions=self.broker.get_positions(),
                           quote=self.broker.get_quote("sh600000"), now=NOW)
        self.assertFalse(d2.allowed)
        self.assertIn("insufficient_cash", d2.reason_codes)
        # 撤单释放冻结
        c = eng.cancel("working-freeze")
        self.assertEqual(c.status, "cancelled")
        self.assertAlmostEqual(self.broker.get_account().frozen_cash, 0.0, places=2)
        self.assertAlmostEqual(self.broker.get_account().available_cash, 10000.0, places=2)

    def test_partial_fills_and_remaining_freeze_cancel(self):
        broker = SimBrokerAdapter(initial_cash=10000.0, fees=FeeSchedule.from_rules(_rules()),
                                  max_fill_qty=200)
        broker.trade_date = "2026-12-28"
        broker.connect()
        broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        o = broker.place_order(_intent(qty=300, price=10.0, cid="partial-market"))
        self.assertEqual(o.status, "partially_filled")
        self.assertEqual(o.filled_qty, 200)
        self.assertEqual(o.remaining_qty, 100)
        self.assertEqual(len(o.fills), 1)
        self.assertEqual(broker.get_position("sh600000").qty, 200)
        self.assertGreater(broker.get_account().frozen_cash, 0)  # 剩余 100 股冻结
        c = broker.cancel_order(o.order_id)
        self.assertEqual(c.status, "cancelled")
        self.assertAlmostEqual(broker.get_account().frozen_cash, 0.0, places=2)
        self.assertEqual(broker.get_position("sh600000").qty, 200)

        # 挂单逐步撮合：先 200 股部分成交，再次撮合剩余 100 股全部成交
        broker2 = SimBrokerAdapter(initial_cash=10000.0, fees=FeeSchedule.from_rules(_rules()),
                                   max_fill_qty=200)
        broker2.trade_date = "2026-12-28"
        broker2.connect()
        broker2.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        o2 = broker2.place_order(_intent(qty=300, price=9.8, cid="partial-working"))
        self.assertEqual(o2.status, "working")
        broker2.set_quote(Quote(code="sh600000", last_price=9.7, prev_close=9.8, age_seconds=1))
        touched = broker2.match_working_orders("sh600000")
        self.assertEqual(len(touched), 1)
        self.assertEqual(o2.status, "partially_filled")
        self.assertEqual(o2.filled_qty, 200)
        self.assertEqual(len(o2.fills), 1)
        broker2.match_working_orders("sh600000")
        self.assertEqual(o2.status, "filled")
        self.assertEqual(o2.filled_qty, 300)
        self.assertEqual(len(o2.fills), 2)
        self.assertEqual(broker2.get_position("sh600000").qty, 300)
        self.assertAlmostEqual(broker2.get_account().frozen_cash, 0.0, places=2)
        # 两次成交均价 9.7
        self.assertAlmostEqual(o2.avg_fill_price, 9.7, places=2)

    def test_sell_realized_pnl_and_equity_history(self):
        self.broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        buy = self.broker.place_order(_intent(qty=300, price=10.0, cid="real-buy"))
        self.assertEqual(buy.status, "filled")
        # 新交易日：记录 12-28 净值快照 + T+1 解禁
        self.broker.new_trading_day("2026-12-29")
        self.assertEqual(self.broker.get_position("sh600000").sellable_qty, 300)
        self.assertEqual(len(self.broker.equity_history()), 1)
        self.assertEqual(self.broker.equity_history()[0]["trade_date"], "2026-12-28")
        self.broker.set_quote(Quote(code="sh600000", last_price=10.5, prev_close=10.0, age_seconds=1))
        pos_before = self.broker.get_position("sh600000")
        avg_cost = pos_before.avg_cost  # 含买入费用、按 4 位小数保存的成本价
        sell = self.broker.place_order(_intent(side="sell", qty=200, price=10.5, cid="real-sell"))
        self.assertEqual(sell.status, "filled")
        fill = sell.fills[0]
        amount = 200 * 10.5
        fees = self.broker.fees.sell_fees(amount)
        # 已实现盈亏 = 卖出净收入 - 200 股市级持仓成本（含买入费用）
        expected = round(amount - fees["total"] - round(avg_cost * 200, 2), 2)
        self.assertAlmostEqual(fill.realized_pnl, expected, places=2)
        self.assertAlmostEqual(self.broker.realized_pnl, expected, places=2)
        self.assertEqual(self.broker.get_position("sh600000").qty, 100)
        self.assertEqual(self.broker.get_position("sh600000").sellable_qty, 100)
        self.broker.record_equity_snapshot("2026-12-29")
        self.broker.record_equity_snapshot("2026-12-29")  # 同一天覆盖不重复
        self.assertEqual(len(self.broker.equity_history()), 2)
        self.assertAlmostEqual(self.broker.equity_history()[-1]["nav"], round(self.broker.get_account().equity / 10000.0, 6), places=4)

    def test_persistence_roundtrip_and_reconnect(self):
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sim_state.json"
            b1 = SimBrokerAdapter(initial_cash=10000.0, fees=FeeSchedule.from_rules(_rules()),
                                  state_path=sp)
            b1.trade_date = "2026-12-28"
            b1.connect()
            b1.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
            b1.place_order(_intent(qty=300, price=10.0, cid="persist-buy"))
            b1.place_order(_intent(qty=200, price=9.5, cid="persist-working"))
            self.assertTrue(sp.exists())
            b2 = SimBrokerAdapter(initial_cash=10000.0, fees=FeeSchedule.from_rules(_rules()),
                                  state_path=sp)
            self.assertTrue(b2.connect())
            self.assertAlmostEqual(b2.cash, b1.cash, places=2)
            self.assertAlmostEqual(b2.frozen_cash, b1.frozen_cash, places=2)
            self.assertEqual(b2.get_position("sh600000").qty, 300)
            self.assertEqual(b2.get_position("sh600000").sellable_qty, 0)
            o = b2.get_order_by_client_id("persist-buy")
            self.assertIsNotNone(o)
            self.assertEqual(o.status, "filled")
            self.assertEqual(b2.get_order_by_client_id("persist-working").status, "working")
            # 幂等：重复 client_order_id 返回原单
            again = b2.place_order(_intent(qty=300, price=10.0, cid="persist-buy"))
            self.assertEqual(again.order_id, o.order_id)
            # 新交易日持久化 T+1 解禁
            b2.new_trading_day("2026-12-29")
            b3 = SimBrokerAdapter(initial_cash=10000.0, fees=FeeSchedule.from_rules(_rules()),
                                  state_path=sp)
            b3.connect()
            self.assertEqual(b3.get_position("sh600000").sellable_qty, 300)
            self.assertEqual(b3.trade_date, "2026-12-29")
            # 断线后拒单
            b3.disconnect()
            rej = b3.place_order(_intent(qty=100, price=10.0, cid="offline"))
            self.assertEqual(rej.status, "rejected")
            self.assertEqual(rej.reject_reason, "broker_not_connected")

    def test_basic_broker_safety_and_query_filters(self):
        # 非整手/价格档位/无行情/停牌/涨停/资金不足/超涨停价
        r = self.broker.place_order(_intent(qty=150, price=10.0, cid="lot-bad"))
        self.assertEqual(r.status, "rejected")
        self.assertEqual(r.reject_reason, "invalid_lot_size")
        r = self.broker.place_order(_intent(qty=300, price=10.005, cid="tick-bad"))
        self.assertEqual(r.status, "rejected")
        self.assertEqual(r.reject_reason, "invalid_price_tick")
        r = self.broker.place_order(_intent(code="sh600001", qty=300, price=10.0, cid="no-quote"))
        self.assertEqual(r.reject_reason, "no_quote_or_suspended")
        self.broker.set_quote(Quote(code="sh600002", last_price=10.0, prev_close=9.8,
                                    is_suspended=True, age_seconds=1))
        r = self.broker.place_order(_intent(code="sh600002", qty=300, price=10.0, cid="susp"))
        self.assertEqual(r.reject_reason, "no_quote_or_suspended")
        self.broker.set_quote(Quote(code="sh600003", last_price=11.0, prev_close=10.0,
                                    limit_up=11.0, is_limit_up=True, age_seconds=1))
        r = self.broker.place_order(_intent(code="sh600003", qty=300, price=11.0, cid="limit-up"))
        self.assertEqual(r.reject_reason, "limit_up_unfillable")
        self.broker.set_quote(Quote(code="sh600004", last_price=10.9, prev_close=10.0,
                                    limit_up=11.0, age_seconds=1))
        r = self.broker.place_order(_intent(code="sh600004", qty=300, price=11.01, cid="above-limit"))
        self.assertEqual(r.reject_reason, "above_limit_up")
        # 资金不足
        b = SimBrokerAdapter(initial_cash=1000.0, fees=FeeSchedule.from_rules(_rules()))
        b.connect()
        b.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        r = b.place_order(_intent(qty=300, price=10.0, cid="cash-insufficient"))
        self.assertEqual(r.reject_reason, "insufficient_cash")
        # 查询过滤
        ok = self.broker.place_order(_intent(qty=300, price=10.0, cid="query-ok"))
        self.assertEqual(ok.status, "filled")
        self.assertEqual(len(self.broker.list_orders(status="filled")), 1)
        # sh600000 上有 2 笔基础校验废单 + 1 笔成交单
        self.assertEqual(len(self.broker.list_orders(strategy_id="swing_selector", code="sh600000")), 3)
        self.assertEqual(len(self.broker.list_orders(status="rejected")), 6)
        self.assertEqual(len(self.broker.list_fills(strategy_id="swing_selector")), 1)

    def test_account_mark_to_market_day_pnl_drawdown(self):
        b = SimBrokerAdapter(initial_cash=10000.0, fees=FeeSchedule.from_rules(_rules()))
        b.trade_date = "2026-12-28"
        b.connect()
        b.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        b.place_order(_intent(qty=300, price=10.0, cid="mtm-buy"))
        a1 = b.get_account()
        self.assertAlmostEqual(a1.equity, 6994.97 + 3000.0, places=2)
        self.assertLess(a1.day_pnl_pct, 0)
        b.set_quote(Quote(code="sh600000", last_price=11.0, prev_close=10.0, age_seconds=1))
        a2 = b.get_account()
        self.assertAlmostEqual(a2.equity, 6994.97 + 3300.0, places=2)
        self.assertGreater(a2.day_pnl_pct, 0)
        b.set_quote(Quote(code="sh600000", last_price=8.5, prev_close=11.0, age_seconds=1))
        a3 = b.get_account()
        self.assertGreater(a3.drawdown_pct, 0.0)
        self.assertLess(a3.day_pnl_pct, -0.04)
        # 新交易日重置日内盈亏基准但保留回撤高点
        b.new_trading_day("2026-12-29")
        a4 = b.get_account()
        self.assertAlmostEqual(a4.day_pnl_pct, 0.0, places=4)
        self.assertGreater(a4.drawdown_pct, 0.0)
        b.set_quote(Quote(code="sh600000", last_price=10.5, prev_close=8.5, age_seconds=1))
        h = b.record_equity_snapshot("2026-12-29")
        self.assertEqual(h["trade_date"], "2026-12-29")
        self.assertEqual(len(b.equity_history()), 2)


if __name__ == "__main__":
    unittest.main()
