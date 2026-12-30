"""The MT5 connector with a fake MetaTrader5 package: runs on any computer, without MT5."""

import asyncio
import sys
import threading
import time
from decimal import Decimal
from types import ModuleType
from types import SimpleNamespace as Data

import pytest
import pytest_asyncio

from app.connectors import mt5 as mt5_module
from app.connectors import safety
from app.connectors.base import AccountInfo, BrokerError, ConnectionLost, OrderRequest, Side
from app.connectors.mt5 import MT5Connector, to_decimal
from app.connectors.safety import LiveTradingNotAllowed, ensure_trading_allowed
from app.connectors.simulated import SimulatedConnector
from tests.helpers import make_settings
from tests.test_connectors import ReadOnlyContract

D = Decimal
LOGIN = 987654321


class FakeMT5(ModuleType):
    """Answers like the real package: floats, and None or False plus last_error()."""

    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_CONTEST, ACCOUNT_TRADE_MODE_REAL = 0, 1, 2
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING, ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 0, 2
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1

    def __init__(self):
        super().__init__("MetaTrader5")
        self.calls = []
        self.error = (1, "Success")
        self.starts = True
        self.terminal = Data(connected=True, trade_allowed=True)
        self.account = Data(
            login=LOGIN, balance=100000.1, equity=99999.33, currency="USD", leverage=100,
            trade_mode=0, margin_mode=2,
        )
        self.symbols = {
            "EURUSD": Data(
                digits=5, point=1e-05, trade_contract_size=100000.0, volume_min=0.01,
                volume_max=500.0, volume_step=0.01, trade_tick_size=1e-05,
                trade_tick_value=1.0, trade_tick_value_profit=1.0, trade_tick_value_loss=1.07,
            )
        }
        self.ticks = {"EURUSD": Data(bid=1.0851, ask=1.08523)}
        self.positions = ()

    def initialize(self, *args, **kwargs):
        self.calls.append(("initialize", args, kwargs))
        return self.starts

    def shutdown(self):
        self.calls.append(("shutdown",))

    def last_error(self):
        return self.error

    def terminal_info(self):
        return self.terminal

    def account_info(self):
        return self.account

    def symbol_select(self, symbol, enable):
        self.calls.append(("symbol_select", symbol, enable))
        return symbol in self.symbols

    def symbol_info(self, symbol):
        return self.symbols.get(symbol)

    def symbol_info_tick(self, symbol):
        return self.ticks.get(symbol)

    def positions_get(self):
        return self.positions

    def order_send(self, *_args):
        raise AssertionError("this step must never send an order")

    order_check = order_send


@pytest.fixture
def fake(monkeypatch):
    module = FakeMT5()
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    monkeypatch.setattr(mt5_module, "_active", None)
    monkeypatch.setattr(mt5_module, "PRICE_PAUSE", 0)
    return module


@pytest_asyncio.fixture
async def broker(fake):
    connector = MT5Connector()
    await connector.connect()
    return connector


class TestFakeMT5Contract(ReadOnlyContract):
    @pytest.fixture
    def broker(self, broker):
        return broker


# --- connecting ---


@pytest.mark.asyncio
async def test_connect_uses_the_terminal_without_a_password(fake):
    await MT5Connector().connect()
    [(_, args, kwargs)] = fake.calls
    assert (args, set(kwargs)) == ((), {"timeout"})


@pytest.mark.asyncio
async def test_connect_with_a_terminal_path(fake):
    path = r"C:\MT5 one\terminal64.exe"
    await MT5Connector(terminal_path=path).connect()
    assert fake.calls[0][1] == (path,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "error", "text"),
    [
        ({"starts": False}, ConnectionLost, "can't reach the MT5 terminal"),
        ({"terminal": None}, ConnectionLost, "not connected to the broker"),
        ({"terminal": Data(connected=False, trade_allowed=True)}, ConnectionLost, "not connected"),
        ({"terminal": Data(connected=True, trade_allowed=False)}, BrokerError, "Algo Trading"),
        ({"account": None}, ConnectionLost, "not logged in"),
    ],
)
async def test_connect_problems(fake, change, error, text):
    fake.error = (-10003, "IPC initialize failed")
    for name, value in change.items():
        setattr(fake, name, value)
    connector = MT5Connector()
    with pytest.raises(error, match=text) as caught:
        await connector.connect()
    assert type(caught.value) is error
    assert "-10003 IPC initialize failed" in str(caught.value)
    if "starts" not in change:
        assert fake.calls[-1] == ("shutdown",)
    with pytest.raises(ConnectionLost):
        await connector.get_account_info()


@pytest.mark.asyncio
async def test_without_the_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", None)  # like on Linux
    with pytest.raises(BrokerError, match="only works on Windows"):
        await MT5Connector().connect()


@pytest.mark.asyncio
async def test_only_one_connection_per_program(fake, broker):
    second = MT5Connector(terminal_path="other")
    with pytest.raises(BrokerError, match="already open"):
        await second.connect()
    await second.disconnect()  # must not disturb the first one
    assert ("shutdown",) not in fake.calls
    await broker.get_account_info()
    await broker.disconnect()
    await second.connect()


@pytest.mark.asyncio
async def test_connection_lost_and_back(fake, broker):
    fake.terminal.connected = False
    with pytest.raises(ConnectionLost):
        await broker.get_price("EURUSD")
    with pytest.raises(ConnectionLost):
        await broker.connect()
    fake.terminal.connected = True
    with pytest.raises(ConnectionLost, match="not connected"):
        await broker.get_price("EURUSD")  # only after connect()
    await broker.connect()
    await broker.get_price("EURUSD")


@pytest.mark.asyncio
async def test_terminal_switched_to_another_account(fake, broker):
    fake.account.login = 111222333
    with pytest.raises(ConnectionLost, match="different account") as first:
        await broker.get_account_info()
    with pytest.raises(BrokerError, match="different account") as second:
        await broker.connect()
    for error in (first, second):
        assert "111222333" not in str(error.value)
        assert str(LOGIN) not in str(error.value)


@pytest.mark.asyncio
async def test_calls_never_overlap(fake, broker, monkeypatch):
    running, most, threads = 0, 0, set()

    def slow(_symbol):
        nonlocal running, most
        running += 1
        most = max(most, running)
        threads.add(threading.get_ident())
        time.sleep(0.02)
        running -= 1
        return fake.ticks["EURUSD"]

    monkeypatch.setattr(fake, "symbol_info_tick", slow)
    # One caller gives up early; its call still runs, and the others must wait for it
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(broker.get_price("EURUSD"), 0.005)
    await asyncio.gather(*(broker.get_price("EURUSD") for _ in range(5)))
    assert most == 1
    assert threading.get_ident() not in threads  # the event loop was never blocked


# --- reading ---


def test_floats_become_exact_decimals():
    assert to_decimal(0.1) == D("0.1") != Decimal(0.1)
    assert to_decimal(1e-05) == D("0.00001")
    assert to_decimal(100) == D("100")


@pytest.mark.asyncio
async def test_account_info(broker):
    assert await broker.get_account_info() == AccountInfo(
        balance=D("100000.1"), equity=D("99999.33"), currency="USD", leverage=100,
        is_demo=True, is_hedging=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "is_demo"), [(0, True), (1, False), (2, False), (99, False)])
async def test_demo_detection(fake, broker, mode, is_demo):
    fake.account.trade_mode = mode
    assert (await broker.get_account_info()).is_demo is is_demo


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "is_hedging"), [(0, False), (1, False), (2, True)])
async def test_hedging_detection(fake, broker, mode, is_hedging):
    fake.account.margin_mode = mode
    assert (await broker.get_account_info()).is_hedging is is_hedging


@pytest.mark.asyncio
async def test_symbol_spec(fake, broker):
    spec = await broker.get_symbol_spec("EURUSD")
    assert (spec.symbol, spec.digits, spec.point) == ("EURUSD", 5, D("0.00001"))
    assert spec.contract_size == D("100000")
    assert (spec.volume_min, spec.volume_max, spec.volume_step) == (D("0.01"), D(500), D("0.01"))
    assert spec.tick_size == D("0.00001")
    assert spec.tick_value == D("1.07")  # the value for a loss, not trade_tick_value
    assert ("symbol_select", "EURUSD", True) in fake.calls


@pytest.mark.asyncio
async def test_price(broker):
    price = await broker.get_price("EURUSD")
    assert (price.bid, price.ask) == (D("1.0851"), D("1.08523"))


@pytest.mark.asyncio
async def test_positions(fake, broker):
    values = {"symbol": "EURUSD", "volume": 0.3, "price_open": 1.085, "profit": -4.2}
    fake.positions = (
        Data(ticket=11, type=0, sl=1.08, tp=0.0, **values),
        Data(ticket=12, type=1, sl=0.0, tp=1.07, **values),
    )
    buy, sell = await broker.get_positions()
    assert (buy.position_id, buy.side, buy.volume) == ("11", Side.BUY, D("0.3"))
    assert (buy.sl, buy.tp, buy.profit) == (D("1.08"), None, D("-4.2"))
    assert (sell.side, sell.sl, sell.tp) == (Side.SELL, None, D("1.07"))


@pytest.mark.asyncio
async def test_unreadable_positions_are_an_error_not_an_empty_list(fake, broker):
    fake.positions, fake.error = None, (-1, "Generic error")
    with pytest.raises(BrokerError, match="Generic error"):
        await broker.get_positions()


@pytest.mark.asyncio
async def test_lost_contact_during_a_call(fake, broker):
    fake.positions, fake.error = None, (-10001, "IPC send failed")
    with pytest.raises(ConnectionLost):
        await broker.get_positions()


@pytest.mark.asyncio
async def test_waits_for_the_first_price(fake, broker, monkeypatch):
    answers = [None, Data(bid=0.0, ask=0.0), Data(bid=1.1, ask=1.2)]
    monkeypatch.setattr(fake, "symbol_info_tick", lambda _symbol: answers.pop(0))
    assert (await broker.get_price("EURUSD")).bid == D("1.1")


@pytest.mark.asyncio
async def test_missing_or_broken_data(fake, broker):
    fake.ticks["EURUSD"] = Data(bid=0.0, ask=0.0)
    with pytest.raises(BrokerError, match="no price"):
        await broker.get_price("EURUSD")
    fake.ticks["EURUSD"] = Data(bid=1.2, ask=1.1)
    with pytest.raises(BrokerError, match="can't use"):
        await broker.get_price("EURUSD")
    fake.symbols["EURUSD"].trade_tick_value_loss = 0.0
    with pytest.raises(BrokerError, match="no tick value"):
        await broker.get_symbol_spec("EURUSD")
    fake.symbols["EURUSD"].trade_tick_value_loss = float("nan")
    with pytest.raises(BrokerError, match="can't use"):
        await broker.get_symbol_spec("EURUSD")


# --- no orders ---


@pytest.mark.asyncio
async def test_trading_is_not_possible_yet(broker):
    order = OrderRequest(
        client_order_id="a", symbol="EURUSD", side=Side.BUY, volume=D("0.01"), sl=D("1.08")
    )
    for attempt in (
        broker.place_order(order),
        broker.modify_position("1", sl=D("1.08"), tp=None),
        broker.close_position("1"),
        broker.find_by_client_order_id("a"),
    ):
        with pytest.raises(NotImplementedError):
            await attempt
    with pytest.raises(NotImplementedError):
        broker.events()


# --- the lock before real money ---


def account(**overrides) -> AccountInfo:
    values = {"balance": D(1), "equity": D(1), "currency": "USD", "leverage": 100}
    return AccountInfo(**(values | overrides))


@pytest.fixture
def allow_live(monkeypatch):
    def switch(on):
        settings = make_settings(allow_live_trading=on)
        monkeypatch.setattr(safety, "get_settings", lambda: settings)

    switch(False)
    return switch


def test_demo_may_trade(allow_live):
    ensure_trading_allowed(account(is_demo=True))


@pytest.mark.parametrize("info", [account(is_demo=False), account(), account(is_demo=None)])
def test_live_may_not_trade(allow_live, info):
    with pytest.raises(LiveTradingNotAllowed):
        ensure_trading_allowed(info)


def test_live_may_trade_with_the_setting_on(allow_live):
    allow_live(True)
    ensure_trading_allowed(account(is_demo=False))


@pytest.mark.asyncio
async def test_simulated_account_counts_as_demo(allow_live):
    broker = SimulatedConnector()
    await broker.connect()
    ensure_trading_allowed(await broker.get_account_info())
