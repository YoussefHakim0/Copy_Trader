"""The common language between the copier and any broker (MT5, cTrader or simulated).

The copier only uses what is defined here, so it doesn't care which broker is behind it.

Rules for every connector:
  - volumes are in lots; money is in the account's currency
  - all money, prices and volumes are Decimal, never float (0.1 + 0.2 is not 0.3 in float)
  - every order has a stop loss, and a stop loss can be moved but never removed
  - the same client_order_id never opens a second position
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, runtime_checkable

from app.models.enums import OrderSide

CLIENT_ORDER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


# --- errors ---


class BrokerError(Exception):
    """Something went wrong at the broker. The errors below are more specific."""


class ConnectionLost(BrokerError):  # noqa: N818
    """No connection. If this happens during place_order, the order may still have been filled:
    reconnect and send it again with the SAME client_order_id."""


class OrderRejected(BrokerError):  # noqa: N818
    """The broker refused to change or close a position."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RateLimited(BrokerError):  # noqa: N818
    """Too many requests. Wait retry_after seconds before the next one."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited, retry after {retry_after} seconds")
        self.retry_after = retry_after


# --- checks used by the dataclasses ---


def require_decimal(name: str, value: object, *, positive: bool = False) -> None:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be a normal number")
    if positive and value <= 0:
        raise ValueError(f"{name} must be greater than 0")


def _now() -> datetime:
    return datetime.now(UTC)


# --- data ---


Side = OrderSide  # the same enum as in the database, so buy is always the same buy


class OrderStatus(StrEnum):
    FILLED = "filled"
    REJECTED = "rejected"


class FillReason(StrEnum):
    OPEN = "open"
    CLOSE = "close"  # we asked for it, full or partial
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"


@dataclass(frozen=True, kw_only=True)
class AccountInfo:
    balance: Decimal  # closed trades only
    equity: Decimal  # balance plus the profit of open positions
    currency: str
    leverage: int
    # A connector that forgets these gets the careful answer
    is_demo: bool = False  # False: real money, or not sure
    is_hedging: bool = False  # can hold a buy and a sell of one symbol at the same time

    def __post_init__(self) -> None:
        require_decimal("balance", self.balance)
        require_decimal("equity", self.equity)


@dataclass(frozen=True, kw_only=True)
class SymbolSpec:
    symbol: str
    digits: int  # decimals in the price
    point: Decimal  # smallest price digit
    contract_size: Decimal  # units in 1 lot
    volume_min: Decimal
    volume_max: Decimal
    volume_step: Decimal
    tick_size: Decimal  # smallest price movement
    tick_value: Decimal  # what one tick is worth for 1 lot, in account currency

    def __post_init__(self) -> None:
        for name in (
            "point", "contract_size", "volume_min", "volume_max", "volume_step",
            "tick_size", "tick_value",
        ):
            require_decimal(name, getattr(self, name), positive=True)


@dataclass(frozen=True, kw_only=True)
class Price:
    symbol: str
    bid: Decimal  # you sell at this price
    ask: Decimal  # you buy at this price
    at: datetime = field(default_factory=_now)

    def __post_init__(self) -> None:
        require_decimal("bid", self.bid, positive=True)
        require_decimal("ask", self.ask, positive=True)
        if self.bid > self.ask:
            raise ValueError("bid must not be higher than ask")


@dataclass(frozen=True, kw_only=True)
class OrderRequest:
    """A market order. It can't be created without a stop loss."""

    client_order_id: str  # our own unique id: makes it safe to send an order again
    symbol: str
    side: Side
    volume: Decimal
    sl: Decimal
    tp: Decimal | None = None
    comment: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.client_order_id, str) or not CLIENT_ORDER_ID_RE.fullmatch(
            self.client_order_id
        ):
            raise ValueError("client_order_id must be 1-64 letters, digits, '-' or '_'")
        if not self.symbol:
            raise ValueError("symbol is required")
        if not isinstance(self.side, Side):
            raise TypeError("side must be Side.BUY or Side.SELL")
        require_decimal("volume", self.volume, positive=True)
        if self.sl is None:
            raise ValueError("a stop loss is required on every order")
        require_decimal("sl", self.sl, positive=True)
        if self.tp is not None:
            require_decimal("tp", self.tp, positive=True)
            if (self.tp <= self.sl) if self.side is Side.BUY else (self.tp >= self.sl):
                raise ValueError("sl and tp must be on opposite sides of the price")


@dataclass(frozen=True, kw_only=True)
class OrderResult:
    status: OrderStatus
    broker_order_id: str | None = None
    position_id: str | None = None
    fill_price: Decimal | None = None
    reject_reason: str | None = None

    def __post_init__(self) -> None:
        if self.status is OrderStatus.FILLED:
            if self.position_id is None:
                raise ValueError("a filled order needs a position_id")
            require_decimal("fill_price", self.fill_price, positive=True)
        elif not self.reject_reason:
            raise ValueError("a rejected order needs a reject_reason")


@dataclass(frozen=True, kw_only=True)
class Position:
    """A snapshot of an open position. Ask again to see changes."""

    position_id: str
    client_order_id: str | None  # None if it wasn't opened by the copier
    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    sl: Decimal | None  # None is only possible if it wasn't opened by the copier
    tp: Decimal | None
    profit: Decimal

    def __post_init__(self) -> None:
        require_decimal("volume", self.volume, positive=True)
        require_decimal("open_price", self.open_price, positive=True)
        require_decimal("profit", self.profit)
        for name in ("sl", "tp"):
            if getattr(self, name) is not None:
                require_decimal(name, getattr(self, name), positive=True)


# --- events ---


@dataclass(frozen=True, kw_only=True)
class FillEvent:
    position_id: str
    client_order_id: str | None
    broker_order_id: str
    symbol: str
    side: Side  # the side of the position, also when it is closed
    volume: Decimal
    price: Decimal
    reason: FillReason
    at: datetime = field(default_factory=_now)


@dataclass(frozen=True, kw_only=True)
class RejectEvent:
    client_order_id: str
    reason: str
    at: datetime = field(default_factory=_now)


@dataclass(frozen=True, kw_only=True)
class DisconnectEvent:
    reason: str
    at: datetime = field(default_factory=_now)


@dataclass(frozen=True, kw_only=True)
class ReconnectEvent:
    """The connection is back. Check the positions again: things may have changed."""

    at: datetime = field(default_factory=_now)


BrokerEvent = FillEvent | RejectEvent | DisconnectEvent | ReconnectEvent


# --- the interface ---


@runtime_checkable
class BrokerConnector(Protocol):
    """One connection to one trading account.

    Every method except connect, disconnect and events raises ConnectionLost while there
    is no connection.
    """

    async def connect(self) -> None:
        """Connect, or connect again. Does nothing if already connected."""

    async def disconnect(self) -> None:
        """Disconnect on purpose. Open positions stay open at the broker."""

    async def get_account_info(self) -> AccountInfo: ...

    async def get_symbol_spec(self, symbol: str) -> SymbolSpec:
        """Raises BrokerError if the symbol doesn't exist."""

    async def get_price(self, symbol: str) -> Price:
        """Raises BrokerError if the symbol doesn't exist or has no price."""

    async def place_order(self, request: OrderRequest) -> OrderResult:
        """Send a market order. A refusal is a normal result with status REJECTED.

        Sending the same client_order_id again returns the first result, also if that was
        a rejection. To really try again after a rejection, use a new client_order_id.
        """

    async def find_by_client_order_id(self, client_order_id: str) -> OrderResult | None:
        """What happened to this order? The original answer, also if the position was closed
        since. None if the broker never received it.

        None allows the copier to send the order again. So only return None if the broker is
        sure: if the order could still be on its way, or in doubt, raise BrokerError.
        """

    async def modify_position(
        self, position_id: str, *, sl: Decimal, tp: Decimal | None
    ) -> Position:
        """Set both SL and TP. tp=None removes the TP; the SL can't be removed.
        Setting the same values again changes nothing.

        Raises OrderRejected if the broker refuses.
        """

    async def close_position(
        self, position_id: str, volume: Decimal | None = None
    ) -> OrderResult:
        """Close everything, or only the given volume. Raises OrderRejected if refused."""

    async def get_positions(self) -> list[Position]:
        """All open positions. A missing one counts as closed, so if the list could be
        incomplete, raise BrokerError instead."""

    def events(self) -> AsyncIterator[BrokerEvent]:
        """Everything that happens, in order: async for event in connector.events().

        Events wait until they are read. Use only one reader per connector.
        """
