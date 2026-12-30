"""MetaTrader 5, READ-ONLY for now: it can look at the account and prices, but not trade.

It attaches to an MT5 terminal on this Windows computer that is already logged in, so no
password is needed here. For errors and logs: never mention the login number.

The MetaTrader5 package has three limits that shape this file:
  - its calls block, so each one runs in a thread
  - it talks to one terminal per process, so all calls share one lock, and only one
    MT5Connector can be connected at a time
  - it doesn't raise errors: it returns None or False, and last_error() says why
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from typing import Any

from app.connectors.base import (
    AccountInfo,
    BrokerError,
    BrokerEvent,
    ConnectionLost,
    OrderRequest,
    OrderResult,
    Position,
    Price,
    Side,
    SymbolSpec,
)

CONNECT_TIMEOUT_MS = 30_000  # the terminal may have to start first
INTERNAL_ERROR = -10_000  # this code and lower: no contact with the terminal
# A symbol that was just added to the Market Watch needs a moment before it has a price
PRICE_TRIES = 5
PRICE_PAUSE = 0.2  # seconds

# A threading lock, not an asyncio one: if we stop waiting for a call, it still runs on in
# its thread, and the next call must wait until it has really ended
_lock = threading.Lock()
_active: MT5Connector | None = None  # who uses the terminal; only changed while locked


def _load_mt5() -> Any:
    try:
        return importlib.import_module("MetaTrader5")
    except ImportError:
        raise BrokerError("the MetaTrader5 package only works on Windows") from None


def to_decimal(value: float) -> Decimal:
    """Through text: Decimal(0.1) would become 0.1000000000000000055..."""
    return Decimal(str(value))


def _level(value: float) -> Decimal | None:
    return to_decimal(value) if value else None  # MT5 says 0 for "no SL" and "no TP"


class MT5Connector:
    def __init__(self, terminal_path: str | None = None) -> None:
        """terminal_path: which terminal64.exe to use. Without it, MT5 picks one itself."""
        self._terminal_path = terminal_path
        self._connected = False
        self._login: int | None = None  # of the first connection; never log this

    # --- reading ---

    async def connect(self) -> None:
        await asyncio.to_thread(self._connect)

    async def disconnect(self) -> None:
        await asyncio.to_thread(self._disconnect)

    async def get_account_info(self) -> AccountInfo:
        return await self._request(self._account_info)

    async def get_symbol_spec(self, symbol: str) -> SymbolSpec:
        return await self._when_ready(lambda mt5: self._symbol_spec(mt5, symbol))

    async def get_price(self, symbol: str) -> Price:
        return await self._when_ready(lambda mt5: self._price(mt5, symbol))

    async def get_positions(self) -> list[Position]:
        return await self._request(self._positions)

    # --- not yet: these need the way orders are placed (step 19) ---

    async def place_order(self, request: OrderRequest) -> OrderResult:
        raise NotImplementedError("the MT5 connector is read-only for now")

    async def find_by_client_order_id(self, client_order_id: str) -> OrderResult | None:
        # Never return None here: that would allow the copier to send an order again
        raise NotImplementedError("the MT5 connector can't look up orders yet")

    async def modify_position(
        self, position_id: str, *, sl: Decimal, tp: Decimal | None
    ) -> Position:
        raise NotImplementedError("the MT5 connector is read-only for now")

    async def close_position(
        self, position_id: str, volume: Decimal | None = None
    ) -> OrderResult:
        raise NotImplementedError("the MT5 connector is read-only for now")

    def events(self) -> AsyncIterator[BrokerEvent]:
        raise NotImplementedError("the MT5 connector has no events yet")

    # --- everything below runs in a thread, while holding the lock ---

    def _connect(self) -> None:
        global _active
        with _lock:
            if self._connected:
                return
            if _active not in (None, self):
                raise BrokerError("another MT5 connection is already open in this program")
            mt5 = _load_mt5()
            path = (self._terminal_path,) if self._terminal_path else ()
            if not mt5.initialize(*path, timeout=CONNECT_TIMEOUT_MS):
                raise ConnectionLost(_describe(mt5, "can't reach the MT5 terminal"))
            try:
                self._check_terminal(mt5)
            except BaseException:
                _active = None
                mt5.shutdown()
                raise
            self._connected = True
            _active = self

    def _check_terminal(self, mt5: Any) -> None:
        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            raise ConnectionLost(_describe(mt5, "the MT5 terminal is not connected to the broker"))
        account = mt5.account_info()
        if account is None:
            raise ConnectionLost(_describe(mt5, "the MT5 terminal is not logged in"))
        if self._login not in (None, account.login):
            raise BrokerError("the MT5 terminal is logged in to a different account than before")
        if not terminal.trade_allowed:
            raise BrokerError(
                _describe(mt5, "switch on the 'Algo Trading' button in the MT5 terminal")
            )
        self._login = account.login

    def _disconnect(self) -> None:
        global _active
        with _lock:
            self._connected = False
            if _active is self:
                _active = None
                _load_mt5().shutdown()

    async def _request[T](self, read: Callable[[Any], T]) -> T:
        def call() -> T:
            with _lock:
                if not self._connected:
                    raise ConnectionLost("not connected")
                mt5 = _load_mt5()
                self._check_still_connected(mt5)
                try:
                    return read(mt5)
                except ConnectionLost:
                    self._connected = False  # so that connect() really connects again
                    raise
                except (TypeError, ValueError) as exc:  # refused by our own data checks
                    raise BrokerError(f"MT5 sent data we can't use: {exc}") from exc

        return await asyncio.to_thread(call)

    def _check_still_connected(self, mt5: Any) -> None:
        terminal, account = mt5.terminal_info(), mt5.account_info()
        problem = None
        if terminal is None or not terminal.connected or account is None:
            problem = _describe(mt5, "the MT5 terminal lost its connection")
        elif account.login != self._login:
            problem = "the MT5 terminal was logged in to a different account"
        if problem:
            self._connected = False
            raise ConnectionLost(problem)

    async def _when_ready[T](self, read: Callable[[Any], T]) -> T:
        for _ in range(PRICE_TRIES - 1):
            try:
                return await self._request(read)
            except _NotReady:
                await asyncio.sleep(PRICE_PAUSE)
        return await self._request(read)

    def _account_info(self, mt5: Any) -> AccountInfo:
        info = _expect(mt5, mt5.account_info(), "no account data")
        return AccountInfo(
            balance=to_decimal(info.balance),
            equity=to_decimal(info.equity),
            currency=info.currency,
            leverage=info.leverage,
            is_demo=info.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO,  # a contest isn't a demo
            is_hedging=info.margin_mode == mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
        )

    def _symbol_spec(self, mt5: Any, symbol: str) -> SymbolSpec:
        _select(mt5, symbol)
        info = _expect(mt5, mt5.symbol_info(symbol), f"no details for {symbol}")
        if not info.trade_tick_value_loss:
            raise _NotReady(f"no tick value for {symbol} yet")
        return SymbolSpec(
            symbol=symbol,
            digits=info.digits,
            point=to_decimal(info.point),
            contract_size=to_decimal(info.trade_contract_size),
            volume_min=to_decimal(info.volume_min),
            volume_max=to_decimal(info.volume_max),
            volume_step=to_decimal(info.volume_step),
            tick_size=to_decimal(info.trade_tick_size),
            # What a tick costs on a losing trade: the value that counts when the SL is hit
            tick_value=to_decimal(info.trade_tick_value_loss),
        )

    def _price(self, mt5: Any, symbol: str) -> Price:
        """The last known price. While the market is closed, that can be an old one."""
        _select(mt5, symbol)
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise _error(mt5, f"no price for {symbol}", _NotReady)
        if not (tick.bid and tick.ask):
            raise _NotReady(f"no price for {symbol} yet")
        return Price(symbol=symbol, bid=to_decimal(tick.bid), ask=to_decimal(tick.ask))

    def _positions(self, mt5: Any) -> list[Position]:
        # None is an error. Never treat it as "no positions": they would count as closed
        found = _expect(mt5, mt5.positions_get(), "can't read the positions")
        return [
            Position(
                position_id=str(p.ticket),
                client_order_id=None,  # step 19 decides where MT5 keeps our id
                symbol=p.symbol,
                side=Side.BUY if p.type == mt5.POSITION_TYPE_BUY else Side.SELL,
                volume=to_decimal(p.volume),
                open_price=to_decimal(p.price_open),
                sl=_level(p.sl),
                tp=_level(p.tp),
                profit=to_decimal(p.profit),
            )
            for p in found
        ]


class _NotReady(BrokerError):  # noqa: N818
    """Try again in a moment. If it stays like this, it is a normal BrokerError."""


def _describe(mt5: Any, problem: str) -> str:
    code, text = mt5.last_error()
    return f"{problem} (MT5: {code} {text})"


def _error(mt5: Any, problem: str, otherwise: type[BrokerError] = BrokerError) -> BrokerError:
    lost = mt5.last_error()[0] <= INTERNAL_ERROR
    return (ConnectionLost if lost else otherwise)(_describe(mt5, problem))


def _expect[T](mt5: Any, answer: T | None, problem: str) -> T:
    if answer is None:
        raise _error(mt5, problem)
    return answer


def _select(mt5: Any, symbol: str) -> None:
    """Add the symbol to the Market Watch, otherwise MT5 gives no price for it."""
    if not mt5.symbol_select(symbol, True):
        raise _error(mt5, f"unknown symbol {symbol}")
