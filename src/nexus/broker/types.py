from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable


@runtime_checkable
class BrokerAdapter(Protocol):
    """Broker-agnostic interface for market marks and account/position queries."""

    def get_position_marks(
        self,
        symbols: list[str],
        option_symbols: list[str] | None = None,
    ) -> dict[str, float]:
        """Return current/EOD mark prices keyed by symbol (equity or OCC option)."""
        ...


@dataclass
class BrokerOrder:
    broker_order_id: str
    client_order_id: str
    status: str
    symbol: str
    side: str
    qty: int
    filled_qty: int
    filled_avg_price: Decimal | None
    submitted_at: str
    filled_at: str | None
    order_class: str | None = None
    legs: list[dict] | None = None


@dataclass
class BrokerAccount:
    cash: Decimal
    buying_power: Decimal
    equity: Decimal
    account_number: str = ""

    @property
    def is_paper(self) -> bool:
        return self.account_number.upper().startswith("PA")


@dataclass
class BrokerCashDividend:
    """Cash dividend corporate action reported by Alpaca market data."""

    corporate_action_id: str
    symbol: str
    ex_date: str
    payable_date: str
    record_date: str
    rate: Decimal
    special: bool = False


@dataclass
class BrokerPosition:
    symbol: str
    qty: int
    avg_entry_price: Decimal
    current_price: Decimal
    unrealized_pl: Decimal


@dataclass
class BrokerOptionPosition:
    symbol: str
    underlying: str
    side: str           # "short" | "long"
    qty: int
    avg_entry_price: Decimal
    current_price: Decimal
    unrealized_pl: Decimal
    strike: Decimal
    expiry: str
    option_right: str   # "call" | "put"


@dataclass
class BrokerOptionActivity:
    """Non-order option lifecycle event reported by the broker's activity feed.

    activity_type: "OPEXP" (expiry), "OPASN" (assignment of a short leg),
    "OPEXC" (exercise of a long leg).
    """

    activity_id: str
    activity_type: str
    symbol: str         # OCC contract symbol
    qty: int            # contracts (absolute value)
    date: str           # YYYY-MM-DD
    created_at: str     # ISO timestamp
