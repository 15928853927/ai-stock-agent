"""执行层数据模型（与具体券商解耦）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Quote:
    code: str
    last_price: float
    prev_close: float | None = None
    limit_up: float | None = None
    limit_down: float | None = None
    is_st: bool = False
    is_suspended: bool = False
    is_limit_up: bool = False
    is_limit_down: bool = False
    age_seconds: float = 0.0
    timestamp: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class PositionSnapshot:
    code: str
    qty: int
    sellable_qty: int = 0
    avg_cost: float = 0.0
    last_price: float = 0.0
    strategy_id: str = ""
    entry_date: str | None = None
    name: str = ""

    @property
    def market_value(self) -> float:
        return round(max(0, int(self.qty)) * float(self.last_price or self.avg_cost), 2)


@dataclass
class AccountSnapshot:
    account_id: str
    cash: float
    equity: float
    positions_value: float = 0.0
    day_pnl_pct: float = 0.0
    drawdown_pct: float = 0.0
    available_cash: float | None = None
    frozen_cash: float = 0.0
    realized_pnl: float = 0.0

    @property
    def usable_cash(self) -> float:
        return float(self.available_cash if self.available_cash is not None else self.cash)


@dataclass
class OrderIntent:
    strategy_id: str
    code: str
    side: str  # buy / sell
    qty: int
    price: float
    client_order_id: str = ""
    name: str = ""
    signal_date: str | None = None
    reason: str = ""
    proxy_mode: bool = False


@dataclass
class Fill:
    fill_id: str
    order_id: str
    client_order_id: str
    code: str
    side: str
    qty: int
    price: float
    amount: float
    fees: dict[str, float]
    trade_date: str
    strategy_id: str = ""
    ts: str = ""
    realized_pnl: float = 0.0


@dataclass
class Order:
    order_id: str
    client_order_id: str
    strategy_id: str
    code: str
    side: str
    qty: int
    price: float
    status: str = "submitted"  # submitted / working / partially_filled / filled / cancelled / rejected
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    reason: str = ""
    reject_reason: str = ""
    name: str = ""
    signal_date: str | None = None
    proxy_mode: bool = False
    created_at: str = ""
    updated_at: str = ""
    fills: list[Fill] = field(default_factory=list)

    @property
    def remaining_qty(self) -> int:
        return max(0, int(self.qty) - int(self.filled_qty))

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id, "client_order_id": self.client_order_id,
            "strategy_id": self.strategy_id, "code": self.code, "name": self.name,
            "side": self.side, "qty": self.qty, "price": round(float(self.price), 4),
            "status": self.status, "filled_qty": self.filled_qty,
            "avg_fill_price": round(float(self.avg_fill_price), 4),
            "reason": self.reason, "reject_reason": self.reject_reason,
            "signal_date": self.signal_date, "proxy_mode": self.proxy_mode,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "fills": [
                {"fill_id": f.fill_id, "qty": f.qty, "price": f.price, "amount": f.amount,
                 "fees": f.fees, "trade_date": f.trade_date, "ts": f.ts,
                 "realized_pnl": round(f.realized_pnl, 2)}
                for f in self.fills
            ],
        }


@dataclass
class RiskCheck:
    name: str
    passed: bool
    detail: str = ""
    code: str = ""
    value: Any = None

    def to_dict(self) -> dict:
        return {"name": self.name, "passed": self.passed, "detail": self.detail,
                "code": self.code, "value": self.value}


@dataclass
class RiskDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    checks: list[RiskCheck] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "reasons": list(self.reasons),
                "checks": [c.to_dict() for c in self.checks]}

    @property
    def reason_codes(self) -> list[str]:
        return [c.code for c in self.checks if not c.passed and c.code]
