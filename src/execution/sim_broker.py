"""模拟券商适配器：内存撮合、部分成交、冻结资金、T+1 可卖、真实费用、幂等与状态持久化。"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from src.execution.broker_base import BrokerAdapter
from src.execution.fees import FeeSchedule
from src.execution.models import (
    AccountSnapshot, Fill, Order, OrderIntent, PositionSnapshot, Quote,
)


class SimBrokerAdapter(BrokerAdapter):
    name = "sim"

    def __init__(self, initial_cash: float = 10000.0, fees: FeeSchedule | None = None,
                 account_id: str = "main", state_path: str | Path | None = None,
                 lot_size: int = 100, tick_size: float = 0.01,
                 max_fill_qty: int | None = None):
        self.account_id = account_id
        self._initial_cash = float(initial_cash)
        self.cash = float(initial_cash)
        self.frozen_cash = 0.0
        self.realized_pnl = 0.0
        self.fees = fees or FeeSchedule()
        self._connected = False
        self._seq = 0
        self._fill_seq = 0
        self._orders: dict[str, Order] = {}
        self._client_index: dict[str, str] = {}
        self._positions: dict[str, PositionSnapshot] = {}
        self._quotes: dict[str, Quote] = {}
        self.day_pnl_pct = 0.0
        self.drawdown_pct = 0.0
        self.trade_date: str = ""
        self._day_start_equity = float(initial_cash)
        self._peak_equity = float(initial_cash)
        self._equity_history: list[dict] = []
        self.lot_size = max(1, int(lot_size))
        self.tick_size = float(tick_size or 0.01)
        self.max_fill_qty = int(max_fill_qty) if max_fill_qty else None
        self.state_path = Path(state_path) if state_path else None
        self._auto_save = bool(self.state_path)
        if self.state_path and self.state_path.exists():
            self.load_state()

    # ---- 状态持久化 ----
    def _order_to_dict(self, o: Order) -> dict:
        return {
            "order_id": o.order_id, "client_order_id": o.client_order_id,
            "strategy_id": o.strategy_id, "code": o.code, "name": o.name,
            "side": o.side, "qty": o.qty, "price": o.price, "status": o.status,
            "filled_qty": o.filled_qty, "avg_fill_price": o.avg_fill_price,
            "reason": o.reason, "reject_reason": o.reject_reason,
            "signal_date": o.signal_date, "proxy_mode": o.proxy_mode,
            "created_at": o.created_at, "updated_at": o.updated_at,
            "fills": [{
                "fill_id": f.fill_id, "order_id": f.order_id,
                "client_order_id": f.client_order_id, "code": f.code, "side": f.side,
                "qty": f.qty, "price": f.price, "amount": f.amount, "fees": f.fees,
                "trade_date": f.trade_date, "strategy_id": f.strategy_id,
                "ts": f.ts, "realized_pnl": f.realized_pnl,
            } for f in o.fills],
        }

    def _order_from_dict(self, d: dict) -> Order:
        fills = [Fill(**{k: v for k, v in x.items() if k in Fill.__dataclass_fields__})
                 for x in d.get("fills") or []]
        return Order(
            order_id=d["order_id"], client_order_id=d["client_order_id"],
            strategy_id=d.get("strategy_id", ""), code=d["code"], side=d["side"],
            qty=int(d["qty"]), price=float(d["price"]), status=d.get("status", "submitted"),
            filled_qty=int(d.get("filled_qty", 0)),
            avg_fill_price=float(d.get("avg_fill_price", 0.0)),
            reason=d.get("reason", ""), reject_reason=d.get("reject_reason", ""),
            name=d.get("name", ""), signal_date=d.get("signal_date"),
            proxy_mode=bool(d.get("proxy_mode", False)),
            created_at=d.get("created_at", ""), updated_at=d.get("updated_at", ""),
            fills=fills,
        )

    def save_state(self) -> None:
        if not self.state_path:
            return
        data = {
            "schema_version": "1.0", "account_id": self.account_id,
            "initial_cash": self._initial_cash, "cash": self.cash,
            "frozen_cash": self.frozen_cash, "realized_pnl": self.realized_pnl,
            "seq": self._seq, "fill_seq": self._fill_seq,
            "trade_date": self.trade_date,
            "day_pnl_pct": self.day_pnl_pct, "drawdown_pct": self.drawdown_pct,
            "day_start_equity": self._day_start_equity, "peak_equity": self._peak_equity,
            "orders": [self._order_to_dict(o) for o in self._orders.values()],
            "positions": [p.__dict__ for p in self._positions.values()],
            "equity_history": self._equity_history,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def load_state(self) -> bool:
        if not self.state_path or not self.state_path.exists():
            return False
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        self.account_id = data.get("account_id", self.account_id)
        self._initial_cash = float(data.get("initial_cash", self._initial_cash))
        self.cash = float(data.get("cash", self._initial_cash))
        self.frozen_cash = float(data.get("frozen_cash", 0.0))
        self.realized_pnl = float(data.get("realized_pnl", 0.0))
        self._seq = int(data.get("seq", 0))
        self._fill_seq = int(data.get("fill_seq", 0))
        self.trade_date = data.get("trade_date", "")
        self.day_pnl_pct = float(data.get("day_pnl_pct", 0.0))
        self.drawdown_pct = float(data.get("drawdown_pct", 0.0))
        self._day_start_equity = float(data.get("day_start_equity", self._initial_cash))
        self._peak_equity = float(data.get("peak_equity", self._initial_cash))
        self._equity_history = list(data.get("equity_history") or [])
        self._orders = {}
        self._client_index = {}
        for od in data.get("orders") or []:
            o = self._order_from_dict(od)
            self._orders[o.order_id] = o
            self._client_index[o.client_order_id] = o.order_id
        self._positions = {}
        for pd in data.get("positions") or []:
            p = PositionSnapshot(**{k: v for k, v in pd.items() if k in PositionSnapshot.__dataclass_fields__})
            if p.qty > 0:
                self._positions[p.code] = p
        return True

    def _persist(self) -> None:
        if self.state_path and self._auto_save:
            self.save_state()

    # ---- lifecycle ----
    def connect(self) -> bool:
        self._connected = True
        return True

    def disconnect(self) -> None:
        self._connected = False
        self._persist()

    def heartbeat(self) -> bool:
        return self._connected

    def new_trading_day(self, trade_date: str | None = None) -> None:
        """新交易日：记录上一日净值快照、T+1 解禁全部持仓可卖并重置日内基准。"""
        if trade_date and self.trade_date and trade_date != self.trade_date:
            self.record_equity_snapshot(self.trade_date)
        if trade_date:
            self.trade_date = trade_date
        for p in self._positions.values():
            p.sellable_qty = int(p.qty)
        acct = self.get_account()
        self._day_start_equity = max(1e-6, acct.equity)
        self.day_pnl_pct = 0.0
        self._persist()

    # ---- market data ----
    def set_quote(self, quote: Quote) -> None:
        self._quotes[quote.code] = quote

    def get_quote(self, code: str) -> Quote | None:
        return self._quotes.get(code)

    def set_day_metrics(self, day_pnl_pct: float = 0.0, drawdown_pct: float = 0.0) -> None:
        self.day_pnl_pct = float(day_pnl_pct)
        self.drawdown_pct = float(drawdown_pct)

    # ---- account ----
    def _mark_positions(self) -> float:
        pos_value = 0.0
        for code, pos in self._positions.items():
            q = self._quotes.get(code)
            if q and q.last_price > 0:
                pos.last_price = float(q.last_price)
            pos_value += pos.market_value
        return round(pos_value, 2)

    def get_account(self) -> AccountSnapshot:
        pos_value = self._mark_positions()
        equity = round(self.cash + pos_value, 2)
        self._peak_equity = max(self._peak_equity, equity)
        base = max(1e-6, self._day_start_equity)
        self.day_pnl_pct = round(equity / base - 1.0, 6)
        self.drawdown_pct = round(max(0.0, 1.0 - equity / max(1e-6, self._peak_equity)), 6)
        return AccountSnapshot(
            account_id=self.account_id, cash=round(self.cash, 2), equity=equity,
            positions_value=pos_value, day_pnl_pct=self.day_pnl_pct,
            drawdown_pct=self.drawdown_pct,
            available_cash=round(max(0.0, self.cash - self.frozen_cash), 2),
            frozen_cash=round(self.frozen_cash, 2),
            realized_pnl=round(self.realized_pnl, 2),
        )

    def get_positions(self) -> dict[str, PositionSnapshot]:
        self._mark_positions()
        return {k: v for k, v in self._positions.items() if v.qty > 0}

    def get_position(self, code: str) -> PositionSnapshot | None:
        return self._positions.get(code)

    def record_equity_snapshot(self, trade_date: str | None = None) -> dict:
        acct = self.get_account()
        td = trade_date or self.trade_date or datetime.now().date().isoformat()
        nav = acct.equity / max(1e-6, self._initial_cash)
        snap = {"trade_date": td, "cash": acct.cash, "frozen_cash": acct.frozen_cash,
                "positions_value": acct.positions_value, "equity": acct.equity,
                "nav": round(nav, 6), "day_pnl_pct": acct.day_pnl_pct,
                "drawdown_pct": acct.drawdown_pct,
                "ts": datetime.now().isoformat(timespec="seconds")}
        for i, old in enumerate(self._equity_history):
            if old.get("trade_date") == td:
                self._equity_history[i] = snap
                break
        else:
            self._equity_history.append(snap)
        self._persist()
        return snap

    def equity_history(self) -> list[dict]:
        return list(self._equity_history)

    # ---- orders ----
    def get_order(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def get_order_by_client_id(self, client_order_id: str) -> Order | None:
        oid = self._client_index.get(client_order_id)
        return self._orders.get(oid) if oid else None

    def list_orders(self, status: str | None = None, code: str | None = None,
                    strategy_id: str | None = None) -> list[Order]:
        out = list(self._orders.values())
        if status:
            out = [o for o in out if o.status == status]
        if code:
            out = [o for o in out if o.code == code]
        if strategy_id:
            out = [o for o in out if o.strategy_id == strategy_id]
        return out

    def list_fills(self, code: str | None = None, strategy_id: str | None = None) -> list[Fill]:
        fills = [f for o in self._orders.values() for f in o.fills]
        if code:
            fills = [f for f in fills if f.code == code]
        if strategy_id:
            fills = [f for f in fills if f.strategy_id == strategy_id]
        fills.sort(key=lambda f: (f.trade_date, f.ts, f.fill_id))
        return fills

    def _ts(self) -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def _is_open_status(status: str) -> bool:
        return status in ("submitted", "working", "partially_filled")

    def _estimate_buy_need(self, qty: int, price: float) -> float:
        amount = round(int(qty) * float(price), 2)
        fees = self.fees.buy_fees(amount)
        return round(amount + fees["total"], 2)

    def _validate_basic(self, intent: OrderIntent) -> str:
        if intent.side not in ("buy", "sell"):
            return "invalid_side"
        if int(intent.qty) <= 0:
            return "invalid_qty"
        if float(intent.price) <= 0:
            return "invalid_price"
        if intent.side == "buy" and int(intent.qty) % self.lot_size != 0:
            return "invalid_lot_size"
        if self.tick_size > 0:
            ratio = float(intent.price) / self.tick_size
            if abs(ratio - round(ratio)) > 1e-6:
                return "invalid_price_tick"
        return ""

    def place_order(self, intent: OrderIntent) -> Order:
        if not self._connected:
            return Order(order_id="", client_order_id=intent.client_order_id,
                         strategy_id=intent.strategy_id, code=intent.code, side=intent.side,
                         qty=int(intent.qty), price=float(intent.price), status="rejected",
                         reject_reason="broker_not_connected", created_at=self._ts(),
                         updated_at=self._ts())
        cid = intent.client_order_id or f"{intent.strategy_id}:{intent.code}:{intent.side}:{intent.qty}"
        existing = self.get_order_by_client_id(cid)
        if existing:
            return existing
        self._seq += 1
        oid = f"SIM-{self._seq:06d}"
        now = self._ts()
        order = Order(order_id=oid, client_order_id=cid, strategy_id=intent.strategy_id,
                      code=intent.code, side=intent.side, qty=int(intent.qty),
                      price=round(float(intent.price), 4), status="submitted",
                      name=intent.name, reason=intent.reason, signal_date=intent.signal_date,
                      proxy_mode=bool(intent.proxy_mode), created_at=now, updated_at=now)
        self._orders[oid] = order
        self._client_index[cid] = oid
        bad = self._validate_basic(intent)
        if bad:
            order.status, order.reject_reason = "rejected", bad
            self._persist()
            return order
        quote = self._quotes.get(intent.code)
        if quote is None or quote.is_suspended or quote.last_price <= 0:
            order.status, order.reject_reason = "rejected", "no_quote_or_suspended"
            self._persist()
            return order
        # 价格限制安全校验（与风控形成第二道防线）
        lu, ld = quote.limit_up, quote.limit_down
        if lu is not None and order.side == "buy" and order.price > float(lu) + 1e-6:
            order.status, order.reject_reason = "rejected", "above_limit_up"
            self._persist()
            return order
        if lu is not None and order.side == "buy" and quote.is_limit_up:
            order.status, order.reject_reason = "rejected", "limit_up_unfillable"
            self._persist()
            return order
        if ld is not None and order.side == "sell" and order.price < float(ld) - 1e-6:
            order.status, order.reject_reason = "rejected", "below_limit_down"
            self._persist()
            return order
        # 挂单冻结资金（买单）
        if order.side == "buy" and not self._marketable(order, quote):
            need = self._estimate_buy_need(order.remaining_qty, order.price)
            if self.cash - self.frozen_cash + 1e-6 < need:
                order.status, order.reject_reason = "rejected", "insufficient_cash"
                self._persist()
                return order
            self.frozen_cash = round(self.frozen_cash + need, 2)
            order.status = "working"
            self._persist()
            return order
        if not self._marketable(order, quote):
            order.status = "working"
            self._persist()
            return order
        self._execute_fill(order, quote)
        self._persist()
        return order

    @staticmethod
    def _marketable(order: Order, quote: Quote) -> bool:
        px = round(float(quote.last_price), 2)
        if order.side == "buy":
            return float(order.price) + 1e-9 >= px
        return float(order.price) - 1e-9 <= px

    def _execute_fill(self, order: Order, quote: Quote) -> None:
        """对可成交委托按 max_fill_qty 分批成交；剩余部分维持 partially_filled。"""
        remaining = order.remaining_qty
        if remaining <= 0:
            return
        was_resting = order.status in ("working", "partially_filled")
        qty = remaining
        if self.max_fill_qty and remaining > self.max_fill_qty:
            # 部分成交数量需保持整手（向下取整到 lot_size；若不足则全部成交）
            chunk = (self.max_fill_qty // self.lot_size) * self.lot_size or self.max_fill_qty
            qty = chunk if chunk < remaining else remaining
        fill_px = round(float(quote.last_price), 2)
        amount = round(qty * fill_px, 2)
        if order.side == "buy":
            fees = self.fees.buy_fees(amount)
            total_cost = round(amount + fees["total"], 2)
            # 挂单时已冻结部分资金，成交时从冻结中释放并转为实际扣款
            if was_resting and self.frozen_cash > 0:
                est = self._estimate_buy_need(qty, order.price)
                release = min(self.frozen_cash, est)
                self.frozen_cash = round(self.frozen_cash - release, 2)
                cash_available = self.cash + release
            else:
                cash_available = self.cash
            if cash_available + 1e-6 < total_cost:
                order.status, order.reject_reason = "rejected", "insufficient_cash"
                return
            self.cash = round(cash_available - total_cost, 2)
            pos = self._positions.get(order.code)
            if pos is None:
                self._positions[order.code] = PositionSnapshot(
                    code=order.code, qty=qty, sellable_qty=0,
                    avg_cost=round(total_cost / qty, 4), last_price=fill_px,
                    strategy_id=order.strategy_id,
                    entry_date=self.trade_date or datetime.now().date().isoformat(),
                    name=order.name,
                )
            else:
                new_qty = pos.qty + qty
                pos.avg_cost = round((pos.avg_cost * pos.qty + total_cost) / new_qty, 4)
                pos.qty = new_qty
                pos.name = pos.name or order.name
                if not pos.strategy_id:
                    pos.strategy_id = order.strategy_id
        else:
            pos = self._positions.get(order.code)
            if pos is None or pos.qty < qty:
                order.status, order.reject_reason = "rejected", "position_insufficient"
                return
            if pos.sellable_qty < qty:
                order.status, order.reject_reason = "rejected", "t1_not_sellable"
                return
            fees = self.fees.sell_fees(amount)
            proceeds = round(amount - fees["total"], 2)
            cost_basis = round(pos.avg_cost * qty, 2)
            realized = round(proceeds - cost_basis, 2)
            pos.qty -= qty
            pos.sellable_qty -= qty
            if pos.qty <= 0:
                self._positions.pop(order.code, None)
            self.cash = round(self.cash + proceeds, 2)
            self.realized_pnl = round(self.realized_pnl + realized, 2)
        self._fill_seq += 1
        fill = Fill(fill_id=f"SIMF-{self._fill_seq:06d}", order_id=order.order_id,
                    client_order_id=order.client_order_id, code=order.code, side=order.side,
                    qty=qty, price=fill_px, amount=amount, fees=fees,
                    trade_date=self.trade_date or datetime.now().date().isoformat(),
                    strategy_id=order.strategy_id, ts=self._ts(),
                    realized_pnl=float(realized) if order.side == "sell" else 0.0)
        order.fills.append(fill)
        new_filled = order.filled_qty + qty
        old_notional = order.avg_fill_price * order.filled_qty
        order.avg_fill_price = round((old_notional + amount) / max(1, new_filled), 4)
        order.filled_qty = new_filled
        # 若立即部分成交后仍有剩余（买单），为剩余数量冻结资金
        if order.side == "buy" and order.remaining_qty > 0 and not was_resting:
            need = self._estimate_buy_need(order.remaining_qty, order.price)
            if self.cash - self.frozen_cash + 1e-6 >= need:
                self.frozen_cash = round(self.frozen_cash + need, 2)
            else:
                # 剩余部分资金不足：保留已成交部分，剩余撤单
                order.status = "partially_filled_cancelled" if order.filled_qty > 0 else "rejected"
                order.reject_reason = "insufficient_cash_remaining"
                order.updated_at = self._ts()
                return
        order.status = "filled" if order.remaining_qty <= 0 else "partially_filled"
        order.updated_at = self._ts()

    def match_working_orders(self, code: str | None = None) -> list[Order]:
        """按最新行情尝试撮合挂单/部分成交单的剩余数量。"""
        touched: list[Order] = []
        for oid in sorted(list(self._orders.keys())):
            o = self._orders[oid]
            if not self._is_open_status(o.status) or o.remaining_qty <= 0:
                continue
            if code and o.code != code:
                continue
            q = self._quotes.get(o.code)
            if q is None or q.is_suspended or q.last_price <= 0:
                continue
            if not self._marketable(o, q):
                continue
            self._execute_fill(o, q)
            touched.append(o)
        if touched:
            self._persist()
        return touched

    def cancel_order(self, order_id: str) -> Order | None:
        order = self._orders.get(order_id)
        if order is None:
            return None
        if order.status in ("submitted", "working", "partially_filled"):
            if order.side == "buy" and order.remaining_qty > 0 and self.frozen_cash > 0:
                est = self._estimate_buy_need(order.remaining_qty, order.price)
                release = min(self.frozen_cash, est)
                self.frozen_cash = round(self.frozen_cash - release, 2)
            order.status = "cancelled"
            order.updated_at = self._ts()
            self._persist()
        return order
