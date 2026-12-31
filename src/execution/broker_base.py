"""券商适配器抽象（模拟/QMT/PTrade 等实现同一接口）。"""
from __future__ import annotations

from abc import ABC, abstractmethod

from src.execution.models import AccountSnapshot, Order, OrderIntent, PositionSnapshot, Quote


class BrokerAdapter(ABC):
    name: str = "base"

    @abstractmethod
    def connect(self) -> bool: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def heartbeat(self) -> bool: ...

    @abstractmethod
    def get_account(self) -> AccountSnapshot: ...

    @abstractmethod
    def get_positions(self) -> dict[str, PositionSnapshot]: ...

    @abstractmethod
    def get_quote(self, code: str) -> Quote | None: ...

    @abstractmethod
    def place_order(self, intent: OrderIntent) -> Order: ...

    @abstractmethod
    def cancel_order(self, order_id: str) -> Order | None: ...

    @abstractmethod
    def get_order(self, order_id: str) -> Order | None: ...

    def get_order_by_client_id(self, client_order_id: str) -> Order | None:
        return None

    def list_orders(self) -> list[Order]:
        return []
