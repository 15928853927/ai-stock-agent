"""执行引擎骨架：交易前风控 → 幂等下单 → 模拟/券商适配器 → 审计日志。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from src.execution.broker_base import BrokerAdapter
from src.execution.models import Order, OrderIntent, RiskDecision
from src.execution.risk import PreTradeRiskEngine


class ExecutionEngine:
    def __init__(self, broker: BrokerAdapter, risk: PreTradeRiskEngine | None = None,
                 audit_path: str | Path | None = None, clock=None):
        self.broker = broker
        self.risk = risk or PreTradeRiskEngine()
        self.audit_path = Path(audit_path) if audit_path else None
        self.clock = clock or datetime.now
        self._rejected: list[dict] = []

    def connect(self) -> bool:
        return self.broker.connect()

    def disconnect(self) -> None:
        self.broker.disconnect()

    def halt(self, reason: str = "manual_kill_switch") -> None:
        self.risk.halt(reason)

    def resume(self) -> None:
        self.risk.resume()

    def _audit(self, event: str, payload: dict) -> None:
        if not self.audit_path:
            return
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"ts": self.clock().isoformat(timespec="seconds"),
                               "event": event, **payload}, ensure_ascii=False)
            with self.audit_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def submit(self, intent: OrderIntent) -> dict:
        # 幂等：同一 client_order_id 已提交过则直接返回已有委托，不重复风控/下单/扣款
        if intent.client_order_id:
            existing = self.broker.get_order_by_client_id(intent.client_order_id)
            if existing is not None:
                return {"allowed": True, "status": existing.status, "order": existing.to_dict(),
                        "client_order_id": existing.client_order_id, "idempotent": True,
                        "risk": {"allowed": True, "checks": [], "reasons": []}}
        now = self.clock()
        account = self.broker.get_account()
        positions = self.broker.get_positions()
        quote = self.broker.get_quote(intent.code)
        decision: RiskDecision = self.risk.validate(
            intent, account=account, positions=positions, quote=quote, now=now)
        if not decision.allowed:
            rec = {
                "allowed": False, "status": "risk_rejected",
                "client_order_id": intent.client_order_id,
                "strategy_id": intent.strategy_id, "code": intent.code,
                "side": intent.side, "qty": int(intent.qty), "price": float(intent.price),
                "reasons": decision.reasons, "reason_codes": decision.reason_codes,
                "checks": decision.to_dict()["checks"],
            }
            self._rejected.append(rec)
            self._audit("order_risk_rejected", {
                "intent": self._intent_dict(intent), "decision": decision.to_dict()})
            return rec
        order: Order = self.broker.place_order(intent)
        self._audit("order_submitted", {
            "intent": self._intent_dict(intent), "order": order.to_dict(),
            "risk": {"allowed": True, "checks_count": len(decision.checks)},
        })
        return {
            "allowed": True, "status": order.status,
            "order": order.to_dict(),
            "client_order_id": order.client_order_id,
            "risk": decision.to_dict(),
        }

    def submit_batch(self, intents: list[OrderIntent]) -> list[dict]:
        return [self.submit(i) for i in intents]

    def cancel(self, client_order_id: str) -> Order | None:
        order = self.broker.get_order_by_client_id(client_order_id)
        if order is None:
            return None
        out = self.broker.cancel_order(order.order_id)
        self._audit("order_cancelled", {"order": out.to_dict() if out else None})
        return out

    def orders(self) -> list[Order]:
        return self.broker.list_orders()

    def rejected(self) -> list[dict]:
        return list(self._rejected)

    def account_snapshot(self) -> dict:
        acc = self.broker.get_account()
        return {"account_id": acc.account_id, "cash": acc.cash, "equity": acc.equity,
                "positions_value": acc.positions_value, "day_pnl_pct": acc.day_pnl_pct,
                "drawdown_pct": acc.drawdown_pct}

    @staticmethod
    def _intent_dict(intent: OrderIntent) -> dict:
        return {
            "strategy_id": intent.strategy_id, "code": intent.code, "name": intent.name,
            "side": intent.side, "qty": int(intent.qty), "price": float(intent.price),
            "client_order_id": intent.client_order_id, "signal_date": intent.signal_date,
            "reason": intent.reason, "proxy_mode": bool(intent.proxy_mode),
        }
