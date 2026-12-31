"""交易费用模型（模拟适配器与交易前风控共用）。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class FeeSchedule:
    commission_rate: float = 0.00025
    commission_min: float = 5.0
    stamp_duty_rate: float = 0.0005
    transfer_fee_rate: float = 0.00001

    @classmethod
    def from_rules(cls, rules: dict | None) -> "FeeSchedule":
        cfg = dict((rules or {}).get("paper_trading") or {})
        cfg.update((rules or {}).get("execution") or {})
        return cls(
            commission_rate=float(cfg.get("commission_rate", 0.00025)),
            commission_min=float(cfg.get("commission_min", 5.0)),
            stamp_duty_rate=float(cfg.get("stamp_duty_rate", 0.0005)),
            transfer_fee_rate=float(cfg.get("transfer_fee_rate", 0.00001)),
        )

    def buy_fees(self, amount: float) -> dict[str, float]:
        if amount <= 0:
            return {"commission": 0.0, "transfer": 0.0, "stamp": 0.0, "total": 0.0}
        comm = round(max(self.commission_min, amount * self.commission_rate), 2)
        transfer = round(amount * self.transfer_fee_rate, 2)
        return {"commission": comm, "transfer": transfer, "stamp": 0.0,
                "total": round(comm + transfer, 2)}

    def sell_fees(self, amount: float) -> dict[str, float]:
        if amount <= 0:
            return {"commission": 0.0, "transfer": 0.0, "stamp": 0.0, "total": 0.0}
        comm = round(max(self.commission_min, amount * self.commission_rate), 2)
        transfer = round(amount * self.transfer_fee_rate, 2)
        stamp = round(amount * self.stamp_duty_rate, 2)
        return {"commission": comm, "transfer": transfer, "stamp": stamp,
                "total": round(comm + transfer + stamp, 2)}
