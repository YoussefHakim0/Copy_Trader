"""A pretend broker in memory, for tests. It never touches the network or real money.

Prices only move when a test calls set_price(). Not simulated: margin, commission, swap
and slippage, so a real broker can refuse or cost more than this one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal

from app.connectors.base import (
    AccountInfo,
    BrokerError,
    BrokerEvent,
    ConnectionLost,
    DisconnectEvent,
    FillEvent,
    FillReason,
    OrderRejected,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Position,
    Price,
    ReconnectEvent,
    RejectEvent,
    Side,
    SymbolSpec,
    require_decimal,
)

CENT = Decimal("0.01")

# Typical values for a USD account. Real ones differ per broker: always ask the broker.
DEFAULT_SYMBOLS = (
    SymbolSpec(
        symbol="EURUSD",
        digits=5,
        point=Decimal("0.00001"),
        contract_size=Decimal("100000"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("100"),
        volume_step=Decimal("0.01"),
        tick_size=Decimal("0.00001"),
        tick_value=Decimal("1"),
    ),
    SymbolSpec(
        symbol="XAUUSD",
        digits=2,
        point=Decimal("0.01"),
        contract_size=Decimal("100"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("50"),
        volume_step=Decimal("0.01"),
        tick_size=Decimal("0.01"),
        tick_value=Decimal("1"),
    ),
    SymbolSpec(
        symbol="US30",
        digits=2,
        point=Decimal("0.01"),
        contract_size=Decimal("1"),
        volume_min=Decimal("0.1"),
        volume_max=Decimal("100"),
        volume_step=Decimal("0.1"),
        tick_size=Decimal("0.01"),
        tick_value=Decimal("0.01"),
    ),
)
DEFAULT_PRICES = {
    "EURUSD": (Decimal("1.08500"), Decimal("1.08510")),
    "XAUUSD": (Decimal("2400.00"), Decimal("2400.30")),
    "US30": (Decimal("40000.00"), Decimal("40002.00")),
}


class SimulatedConnector:
    def __init__(
        self,
        balance: Decimal = Decimal("100000"),
        *,
        currency: str = "USD",
        leverage: int = 100,
    ) -> None:
        require_decimal("balance", balance, positive=True)
        self._balance = balance
        self._currency = currency
        self._leverage = leverage
        self._specs = {spec.symbol: spec for spec in DEFAULT_SYMBOLS}
        self._prices = {
            symbol: Price(symbol=symbol, bid=bid, ask=ask)
            for symbol, (bid, ask) in DEFAULT_PRICES.items()
        }
        self._positions: dict[str, Position] = {}
        self._orders: dict[str, tuple[OrderRequest, OrderResult]] = {}  # by client_order_id
        self._events: asyncio.Queue[BrokerEvent] = asyncio.Queue()
        self._last_id = 0
        self._connected = False
        self._was_connected = False
        # Failures a test has asked for
        self._latency = 0.0
        self._reject_reason: str | None = None
        self._lose_reply: type[Exception] | None = None

    # --- controls for tests, not part of the BrokerConnector interface ---

    def set_price(self, symbol: str, bid: Decimal, ask: Decimal) -> None:
        """Move the market. Positions whose SL or TP is reached are closed.

        This also works while disconnected: the market doesn't wait for us.
        """
        if symbol not in self._specs:
            raise ValueError(f"unknown symbol {symbol}")
        self._prices[symbol] = Price(symbol=symbol, bid=bid, ask=ask)
        for position in list(self._positions.values()):
            if position.symbol == symbol and (reason := self._level_reached(position)):
                self._close(position, position.volume, reason)

    def reject_next_order(self, reason: str = "rejected by test") -> None:
        self._reject_reason = reason

    def lose_next_order_reply(self, *, disconnect: bool = True) -> None:
        """The next order, change or close is handled, but we never hear about it: because
        the connection drops, or with disconnect=False because the answer takes too long."""
        self._lose_reply = ConnectionLost if disconnect else TimeoutError

    def drop_connection(self, reason: str = "connection lost") -> None:
        """An unexpected disconnect. Call connect() to come back."""
        if self._connected:
            self._connected = False
            self._events.put_nowait(DisconnectEvent(reason=reason))

    def set_latency(self, seconds: float) -> None:
        """Make every request take this long."""
        self._latency = seconds

    # --- the BrokerConnector interface ---

    async def connect(self) -> None:
        await asyncio.sleep(self._latency)
        if self._connected:
            return
        self._connected = True
        if self._was_connected:
            self._events.put_nowait(ReconnectEvent())
        self._was_connected = True

    async def disconnect(self) -> None:
        self.drop_connection("requested")

    async def get_account_info(self) -> AccountInfo:
        await self._request()
        open_profit = sum((self._profit(p) for p in self._positions.values()), Decimal(0))
        return AccountInfo(
            balance=self._balance,
            equity=self._balance + open_profit,
            currency=self._currency,
            leverage=self._leverage,
            is_demo=True,
            is_hedging=True,
        )

    async def get_symbol_spec(self, symbol: str) -> SymbolSpec:
        await self._request()
        if symbol not in self._specs:
            raise BrokerError(f"unknown symbol {symbol}")
        return self._specs[symbol]

    async def get_price(self, symbol: str) -> Price:
        await self._request()
        if symbol not in self._prices:
            raise BrokerError(f"unknown symbol {symbol}")
        return self._prices[symbol]

    async def place_order(self, request: OrderRequest) -> OrderResult:
        await self._request()
        # No "await" from here on, so two equal orders at the same moment can't both get in
        known = self._orders.get(request.client_order_id)
        if known:
            first_request, result = known
            if first_request != request:
                raise ValueError(
                    f"client_order_id {request.client_order_id} was used for a different order"
                )
            return result

        reason = self._reject_reason or self._order_problem(request)
        self._reject_reason = None
        result = self._reject(request, reason) if reason else self._open(request)
        self._orders[request.client_order_id] = (request, result)

        self._maybe_lose_reply()
        return result

    async def find_by_client_order_id(self, client_order_id: str) -> OrderResult | None:
        await self._request()
        known = self._orders.get(client_order_id)
        return known[1] if known else None

    async def modify_position(
        self, position_id: str, *, sl: Decimal, tp: Decimal | None
    ) -> Position:
        await self._request()
        position = self._get_open(position_id)
        if sl is None:
            raise ValueError("a stop loss can't be removed")
        require_decimal("sl", sl, positive=True)
        if tp is not None:
            require_decimal("tp", tp, positive=True)
        if problem := self._levels_problem(position.symbol, position.side, sl, tp):
            raise OrderRejected(problem)
        self._positions[position_id] = replace(position, sl=sl, tp=tp)
        self._maybe_lose_reply()
        return self._snapshot(self._positions[position_id])

    async def close_position(
        self, position_id: str, volume: Decimal | None = None
    ) -> OrderResult:
        await self._request()
        position = self._get_open(position_id)
        if volume is None:
            volume = position.volume
        require_decimal("volume", volume, positive=True)
        if volume > position.volume:
            raise OrderRejected(f"can't close {volume}: only {position.volume} is open")
        if volume < position.volume:
            for part in (volume, position.volume - volume):  # both must be a valid size
                if problem := self._volume_problem(position.symbol, part):
                    raise OrderRejected(problem)
        result = self._close(position, volume, FillReason.CLOSE)
        self._maybe_lose_reply()
        return result

    async def get_positions(self) -> list[Position]:
        await self._request()
        return [self._snapshot(p) for p in self._positions.values()]

    async def events(self) -> AsyncIterator[BrokerEvent]:
        while True:
            yield await self._events.get()

    # --- inside the pretend broker ---

    async def _request(self) -> None:
        """What every request goes through: a connection before and after the delay."""
        if self._connected:
            await asyncio.sleep(self._latency)
        if not self._connected:
            raise ConnectionLost("not connected")

    def _maybe_lose_reply(self) -> None:
        if error := self._lose_reply:
            self._lose_reply = None
            if error is ConnectionLost:
                self.drop_connection()
            raise error("no reply")

    def _next_id(self) -> str:
        self._last_id += 1
        return str(self._last_id)

    def _get_open(self, position_id: str) -> Position:
        if position_id not in self._positions:
            raise OrderRejected(f"position {position_id} is not open")
        return self._positions[position_id]

    def _order_problem(self, request: OrderRequest) -> str | None:
        if request.symbol not in self._specs:
            return f"unknown symbol {request.symbol}"
        return self._volume_problem(request.symbol, request.volume) or self._levels_problem(
            request.symbol, request.side, request.sl, request.tp
        )

    def _volume_problem(self, symbol: str, volume: Decimal) -> str | None:
        spec = self._specs[symbol]
        if volume < spec.volume_min:
            return f"volume {volume} is below the minimum of {spec.volume_min}"
        if volume > spec.volume_max:
            return f"volume {volume} is above the maximum of {spec.volume_max}"
        if (volume - spec.volume_min) % spec.volume_step != 0:
            return f"volume {volume} doesn't fit the step of {spec.volume_step}"
        return None

    def _levels_problem(
        self, symbol: str, side: Side, sl: Decimal, tp: Decimal | None
    ) -> str | None:
        tick = self._specs[symbol].tick_size
        if sl % tick != 0 or (tp is not None and tp % tick != 0):
            return f"sl and tp must be multiples of {tick}"
        price = self._exit_price(symbol, side)
        if side is Side.BUY:
            if sl >= price:
                return f"sl {sl} must be below the price of {price} for a buy"
            if tp is not None and tp <= price:
                return f"tp {tp} must be above the price of {price} for a buy"
        else:
            if sl <= price:
                return f"sl {sl} must be above the price of {price} for a sell"
            if tp is not None and tp >= price:
                return f"tp {tp} must be below the price of {price} for a sell"
        return None

    def _exit_price(self, symbol: str, side: Side) -> Decimal:
        """A buy is closed by selling at the bid, a sell by buying at the ask."""
        price = self._prices[symbol]
        return price.bid if side is Side.BUY else price.ask

    def _level_reached(self, position: Position) -> FillReason | None:
        price = self._exit_price(position.symbol, position.side)
        direction = 1 if position.side is Side.BUY else -1
        if position.sl is not None and (price - position.sl) * direction <= 0:
            return FillReason.STOP_LOSS
        if position.tp is not None and (price - position.tp) * direction >= 0:
            return FillReason.TAKE_PROFIT
        return None

    def _profit(self, position: Position, volume: Decimal | None = None) -> Decimal:
        """Price movement in ticks, times the value of a tick, times the volume."""
        spec = self._specs[position.symbol]
        move = self._exit_price(position.symbol, position.side) - position.open_price
        if position.side is Side.SELL:
            move = -move
        volume = position.volume if volume is None else volume
        profit = move / spec.tick_size * spec.tick_value * volume
        return profit.quantize(CENT, rounding=ROUND_HALF_UP)

    def _snapshot(self, position: Position) -> Position:
        return replace(position, profit=self._profit(position))

    def _reject(self, request: OrderRequest, reason: str) -> OrderResult:
        self._events.put_nowait(
            RejectEvent(client_order_id=request.client_order_id, reason=reason)
        )
        return OrderResult(status=OrderStatus.REJECTED, reject_reason=reason)

    def _open(self, request: OrderRequest) -> OrderResult:
        price = self._prices[request.symbol]
        position = Position(
            position_id=self._next_id(),
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            volume=request.volume,
            open_price=price.ask if request.side is Side.BUY else price.bid,
            sl=request.sl,
            tp=request.tp,
            profit=Decimal(0),
        )
        self._positions[position.position_id] = position
        return self._filled(position, request.volume, position.open_price, FillReason.OPEN)

    def _close(self, position: Position, volume: Decimal, reason: FillReason) -> OrderResult:
        self._balance += self._profit(position, volume)
        if volume == position.volume:
            del self._positions[position.position_id]
        else:
            self._positions[position.position_id] = replace(
                position, volume=position.volume - volume
            )
        price = self._exit_price(position.symbol, position.side)
        return self._filled(position, volume, price, reason)

    def _filled(
        self, position: Position, volume: Decimal, price: Decimal, reason: FillReason
    ) -> OrderResult:
        order_id = self._next_id()
        self._events.put_nowait(
            FillEvent(
                position_id=position.position_id,
                client_order_id=position.client_order_id,
                broker_order_id=order_id,
                symbol=position.symbol,
                side=position.side,
                volume=volume,
                price=price,
                reason=reason,
            )
        )
        return OrderResult(
            status=OrderStatus.FILLED,
            broker_order_id=order_id,
            position_id=position.position_id,
            fill_price=price,
        )
