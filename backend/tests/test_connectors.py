"""Tests for the broker connectors.

BrokerContract holds the rules every connector must follow, and ReadOnlyContract the part
that places no orders. They only use the
BrokerConnector interface, so the same tests can run on a real DEMO account later:
make a class like TestSimulatedContract with its own "broker" fixture.
"""

import asyncio
import inspect
import uuid
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal

import pytest
import pytest_asyncio

from app.connectors.base import (
    AccountInfo,
    BrokerConnector,
    BrokerError,
    ConnectionLost,
    DisconnectEvent,
    FillEvent,
    FillReason,
    OrderRejected,
    OrderRequest,
    OrderResult,
    OrderStatus,
    Price,
    ReconnectEvent,
    RejectEvent,
    Side,
)
from app.connectors.mt5 import MT5Connector
from app.connectors.simulated import SimulatedConnector

D = Decimal


def make_order(**overrides) -> OrderRequest:
    values = {
        "client_order_id": uuid.uuid4().hex,
        "symbol": "EURUSD",
        "side": Side.BUY,
        "volume": D("1"),
        "sl": D("1.08000"),
    }
    return OrderRequest(**(values | overrides))


async def next_event(broker):
    async for event in broker.events():
        return event


async def read_event(broker):
    return await asyncio.wait_for(next_event(broker), timeout=10)


# --- the data itself ---


def test_order_without_stop_loss_is_impossible():
    values = {"client_order_id": "a", "symbol": "EURUSD", "side": Side.BUY, "volume": D("1")}
    with pytest.raises(TypeError):
        OrderRequest(**values)
    for bad in (None, D("0"), D("-1"), D("NaN"), D("Infinity")):
        with pytest.raises(ValueError):
            OrderRequest(**values, sl=bad)


def test_stop_loss_cannot_be_removed_from_an_order():
    order = make_order()
    with pytest.raises(FrozenInstanceError):
        order.sl = None
    with pytest.raises(ValueError):
        replace(order, sl=None)


@pytest.mark.parametrize("field", ["volume", "sl", "tp"])
def test_floats_are_refused(field):
    with pytest.raises(TypeError):
        make_order(**{field: 1.5})


@pytest.mark.parametrize(
    "bad",
    [
        {"volume": D("0")},
        {"client_order_id": ""},
        {"client_order_id": "has spaces"},
        {"symbol": ""},
        {"tp": D("1.07000")},  # below the SL of a buy
        {"side": Side.SELL, "tp": D("1.09000")},  # above the SL of a sell
    ],
)
def test_nonsense_orders_are_refused(bad):
    with pytest.raises(ValueError):
        make_order(**bad)


def test_other_data_is_checked_too():
    with pytest.raises(TypeError):
        AccountInfo(balance=1.0, equity=D("1"), currency="USD", leverage=100)
    with pytest.raises(ValueError):
        Price(symbol="EURUSD", bid=D("1.2"), ask=D("1.1"))
    with pytest.raises(ValueError):
        OrderResult(status=OrderStatus.REJECTED)  # no reason


@pytest.mark.parametrize("connector", [SimulatedConnector, MT5Connector])
def test_connector_has_exactly_the_interface_methods(connector):
    assert issubclass(connector, BrokerConnector)
    for name, method in inspect.getmembers(BrokerConnector, inspect.isfunction):
        if not name.startswith("_"):
            expected = inspect.signature(method)
            assert inspect.signature(getattr(connector, name)) == expected, name


# --- the contract: every connector must pass these ---


@pytest.mark.asyncio
class ReadOnlyContract:
    """The rules for reading. Places no orders, and it doesn't matter if positions are open.
    A subclass provides the "broker" fixture: connected."""

    symbol = "EURUSD"

    async def test_account_spec_and_price(self, broker):
        account = await broker.get_account_info()
        assert account.balance > 0
        assert account.equity > 0
        assert account.currency
        assert (await broker.get_symbol_spec(self.symbol)).symbol == self.symbol
        price = await broker.get_price(self.symbol)
        assert 0 < price.bid <= price.ask

    async def test_spec_fits_together(self, broker):
        spec = await broker.get_symbol_spec(self.symbol)
        assert spec.point == D(1).scaleb(-spec.digits)
        assert spec.volume_min <= spec.volume_max
        assert (await broker.get_price(self.symbol)).bid % spec.point == 0

    async def test_reading_an_unknown_symbol(self, broker):
        with pytest.raises(BrokerError):
            await broker.get_symbol_spec("NOSUCHSYMBOL")
        with pytest.raises(BrokerError):
            await broker.get_price("NOSUCHSYMBOL")

    async def test_reading_needs_a_connection(self, broker):
        await broker.connect()  # already connected: nothing happens
        before = {p.position_id for p in await broker.get_positions()}
        await broker.disconnect()
        for read in (
            broker.get_account_info(),
            broker.get_symbol_spec(self.symbol),
            broker.get_price(self.symbol),
            broker.get_positions(),
        ):
            with pytest.raises(ConnectionLost):
                await read
        await broker.connect()
        assert {p.position_id for p in await broker.get_positions()} == before


@pytest.mark.asyncio
class BrokerContract(ReadOnlyContract):
    """A subclass provides the "broker" fixture: connected, and with no open positions.

    On a real connection the market moves during the test, so nothing here depends on
    exact prices or profits.
    """

    async def order(self, broker, side=Side.BUY, steps=2, **overrides) -> OrderRequest:
        """A valid order with the SL and TP 1% away from the price."""
        spec = await broker.get_symbol_spec(self.symbol)
        price = await broker.get_price(self.symbol)
        below = (price.bid * D("0.99")).quantize(spec.tick_size)
        above = (price.ask * D("1.01")).quantize(spec.tick_size)
        values = {
            "symbol": self.symbol,
            "side": side,
            "volume": spec.volume_min + spec.volume_step * (steps - 1),
            "sl": below if side is Side.BUY else above,
            "tp": above if side is Side.BUY else below,
        }
        return make_order(**(values | overrides))

    async def test_equity_is_the_balance_while_nothing_is_open(self, broker):
        account = await broker.get_account_info()
        assert account.equity == account.balance

    async def test_order_for_an_unknown_symbol(self, broker):
        result = await broker.place_order(await self.order(broker, symbol="NOSUCHSYMBOL"))
        assert result.status is OrderStatus.REJECTED

    @pytest.mark.parametrize("side", list(Side))
    async def test_order_opens_a_position_with_its_stop_loss(self, broker, side):
        order = await self.order(broker, side)
        result = await broker.place_order(order)
        assert result.status is OrderStatus.FILLED
        [position] = await broker.get_positions()
        assert position.position_id == result.position_id
        assert position.client_order_id == order.client_order_id
        assert (position.symbol, position.side) == (self.symbol, side)
        assert (position.volume, position.sl, position.tp) == (order.volume, order.sl, order.tp)
        assert position.open_price == result.fill_price

    @pytest.mark.parametrize("side", list(Side))
    async def test_wrong_side_stop_loss_is_rejected(self, broker, side):
        good = await self.order(broker, side)
        result = await broker.place_order(replace(good, sl=good.tp, tp=None))
        assert result.status is OrderStatus.REJECTED
        assert result.reject_reason
        assert await broker.get_positions() == []

    async def test_bad_volumes_are_rejected(self, broker):
        spec = await broker.get_symbol_spec(self.symbol)
        too_small = spec.volume_min / 2
        too_big = spec.volume_max + spec.volume_step
        between_steps = spec.volume_min + spec.volume_step / 2
        for volume in (too_small, too_big, between_steps):
            result = await broker.place_order(await self.order(broker, volume=volume))
            assert result.status is OrderStatus.REJECTED
            assert result.reject_reason
        assert await broker.get_positions() == []

    async def test_same_order_twice_opens_one_position(self, broker):
        order = await self.order(broker)
        first = await broker.place_order(order)
        assert await broker.place_order(order) == first
        assert len(await broker.get_positions()) == 1

    async def test_same_order_twice_at_the_same_moment(self, broker):
        order = await self.order(broker)
        first, second = await asyncio.gather(broker.place_order(order), broker.place_order(order))
        assert first == second
        assert len(await broker.get_positions()) == 1

    async def test_same_order_after_a_reconnect(self, broker):
        order = await self.order(broker)
        first = await broker.place_order(order)
        await broker.disconnect()
        await broker.connect()
        assert await broker.place_order(order) == first
        assert len(await broker.get_positions()) == 1

    async def test_find_by_client_order_id(self, broker):
        order = await self.order(broker)
        assert await broker.find_by_client_order_id(order.client_order_id) is None
        result = await broker.place_order(order)
        assert await broker.find_by_client_order_id(order.client_order_id) == result
        await broker.close_position(result.position_id)  # it stays findable
        assert await broker.find_by_client_order_id(order.client_order_id) == result

    async def test_modify_sl_and_tp(self, broker):
        order = await self.order(broker)
        spec = await broker.get_symbol_spec(self.symbol)
        position_id = (await broker.place_order(order)).position_id
        new_sl = order.sl + spec.tick_size * 10
        changed = await broker.modify_position(position_id, sl=new_sl, tp=None)
        assert (changed.sl, changed.tp) == (new_sl, None)
        [position] = await broker.get_positions()
        assert (position.sl, position.tp) == (new_sl, None)

    async def test_modify_cannot_remove_or_misplace_the_stop_loss(self, broker):
        order = await self.order(broker)
        position_id = (await broker.place_order(order)).position_id
        with pytest.raises(ValueError):
            await broker.modify_position(position_id, sl=None, tp=None)
        with pytest.raises(OrderRejected):
            await broker.modify_position(position_id, sl=order.tp, tp=None)
        [position] = await broker.get_positions()
        assert position.sl == order.sl

    async def test_partial_close_then_full_close(self, broker):
        spec = await broker.get_symbol_spec(self.symbol)
        order = await self.order(broker, steps=3)
        position_id = (await broker.place_order(order)).position_id

        result = await broker.close_position(position_id, spec.volume_min)
        assert (result.status, result.position_id) == (OrderStatus.FILLED, position_id)
        [position] = await broker.get_positions()
        assert position.volume == order.volume - spec.volume_min
        assert (position.sl, position.tp) == (order.sl, order.tp)  # still protected

        await broker.close_position(position_id)
        assert await broker.get_positions() == []
        account = await broker.get_account_info()
        assert account.equity == account.balance

    async def test_bad_closes_are_rejected(self, broker):
        spec = await broker.get_symbol_spec(self.symbol)
        order = await self.order(broker)
        position_id = (await broker.place_order(order)).position_id
        for volume in (order.volume + spec.volume_step, spec.volume_min / 2):
            with pytest.raises(OrderRejected):
                await broker.close_position(position_id, volume)
        [position] = await broker.get_positions()
        assert position.volume == order.volume

    async def test_closed_position_cannot_be_used_again(self, broker):
        order = await self.order(broker)
        position_id = (await broker.place_order(order)).position_id
        await broker.close_position(position_id)
        with pytest.raises(OrderRejected):
            await broker.close_position(position_id)
        with pytest.raises(OrderRejected):
            await broker.modify_position(position_id, sl=order.sl, tp=None)

    async def test_disconnect_and_reconnect(self, broker):
        order = await self.order(broker)
        position_id = (await broker.place_order(order)).position_id
        await broker.disconnect()
        for request in (
            broker.get_account_info(),
            broker.get_symbol_spec(self.symbol),
            broker.get_price(self.symbol),
            broker.place_order(replace(order, client_order_id="while-offline")),
            broker.find_by_client_order_id(order.client_order_id),
            broker.modify_position(position_id, sl=order.sl, tp=None),
            broker.close_position(position_id),
            broker.get_positions(),
        ):
            with pytest.raises(ConnectionLost):
                await request
        await broker.connect()
        [position] = await broker.get_positions()  # still open, and nothing was added
        assert position.position_id == position_id

    async def test_events_arrive_in_order(self, broker):
        order = await self.order(broker)
        result = await broker.place_order(order)
        rejected = await self.order(broker, symbol="NOSUCHSYMBOL")
        await broker.place_order(rejected)
        await broker.close_position(result.position_id)
        await broker.disconnect()
        await broker.connect()

        opened = await read_event(broker)
        assert isinstance(opened, FillEvent)
        assert (opened.reason, opened.position_id) == (FillReason.OPEN, result.position_id)
        assert (opened.volume, opened.price) == (order.volume, result.fill_price)
        refused = await read_event(broker)
        assert isinstance(refused, RejectEvent)
        assert refused.client_order_id == rejected.client_order_id
        closed = await read_event(broker)
        assert isinstance(closed, FillEvent)
        assert closed.reason is FillReason.CLOSE
        assert isinstance(await read_event(broker), DisconnectEvent)
        assert isinstance(await read_event(broker), ReconnectEvent)


class TestSimulatedContract(BrokerContract):
    @pytest_asyncio.fixture(params=["EURUSD", "XAUUSD", "US30"])
    async def broker(self, request):
        self.symbol = request.param
        broker = SimulatedConnector()
        await broker.connect()
        return broker


# --- only for the simulator: exact prices and failures on demand ---


@pytest_asyncio.fixture
async def sim():
    broker = SimulatedConnector(balance=D("10000"))
    await broker.connect()
    broker.set_price("EURUSD", D("1.08500"), D("1.08510"))
    return broker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("symbol", "side", "volume", "start", "sl", "end", "profit"),
    [
        # 40 pips x 10 USD per pip per lot x 0.5 lot
        ("EURUSD", Side.BUY, "0.5", "1.08000", "1.07000", "1.08400", "200.00"),
        ("EURUSD", Side.SELL, "0.5", "1.08000", "1.09000", "1.08400", "-200.00"),
        # 5.50 USD x 100 ounces x 0.1 lot
        ("XAUUSD", Side.BUY, "0.1", "2400.00", "2300.00", "2405.50", "55.00"),
        ("XAUUSD", Side.SELL, "0.1", "2400.00", "2500.00", "2405.50", "-55.00"),
        # 150 points x 1 USD x 2 lots
        ("US30", Side.BUY, "2", "40000.00", "39000.00", "39850.00", "-300.00"),
        ("US30", Side.SELL, "2", "40000.00", "41000.00", "39850.00", "300.00"),
    ],
)
async def test_profit_balance_and_equity(sim, symbol, side, volume, start, sl, end, profit):
    sim.set_price(symbol, D(start), D(start))
    order = make_order(symbol=symbol, side=side, volume=D(volume), sl=D(sl))
    result = await sim.place_order(order)
    sim.set_price(symbol, D(end), D(end))

    [position] = await sim.get_positions()
    assert position.profit == D(profit)
    account = await sim.get_account_info()
    assert (account.balance, account.equity) == (D("10000"), D("10000") + D(profit))

    await sim.close_position(result.position_id)
    account = await sim.get_account_info()
    assert account.balance == account.equity == D("10000") + D(profit)


@pytest.mark.asyncio
async def test_the_spread_is_a_cost(sim):
    result = await sim.place_order(make_order())
    assert result.fill_price == D("1.08510")  # bought at the ask
    assert (await sim.get_account_info()).equity == D("9990.00")  # would sell at the bid


@pytest.mark.asyncio
async def test_partial_close_books_only_that_part(sim):
    sim.set_price("EURUSD", D("1.08000"), D("1.08000"))
    result = await sim.place_order(make_order(sl=D("1.07000")))
    sim.set_price("EURUSD", D("1.08100"), D("1.08100"))  # +100 USD for 1 lot
    await sim.close_position(result.position_id, D("0.3"))
    account = await sim.get_account_info()
    assert (account.balance, account.equity) == (D("10030.00"), D("10100.00"))


@pytest.mark.asyncio
async def test_partial_close_must_leave_a_valid_rest(sim):
    order = make_order(symbol="US30", volume=D("0.2"), sl=D("39000"))
    result = await sim.place_order(order)
    with pytest.raises(OrderRejected, match="step"):
        await sim.close_position(result.position_id, D("0.15"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "sl", "tp", "price", "reason"),
    [
        (Side.BUY, "1.07000", "1.09000", "1.07000", FillReason.STOP_LOSS),
        (Side.BUY, "1.07000", "1.09000", "1.09000", FillReason.TAKE_PROFIT),
        (Side.SELL, "1.09000", "1.07000", "1.09000", FillReason.STOP_LOSS),
        (Side.SELL, "1.09000", "1.07000", "1.07000", FillReason.TAKE_PROFIT),
    ],
)
async def test_sl_and_tp_close_the_position(sim, side, sl, tp, price, reason):
    await sim.place_order(make_order(side=side, sl=D(sl), tp=D(tp)))
    sim.set_price("EURUSD", D(price), D(price))
    assert await sim.get_positions() == []
    await read_event(sim)  # the open
    assert (await read_event(sim)).reason is reason


@pytest.mark.asyncio
async def test_price_gap_closes_at_the_worse_price(sim):
    sim.set_price("EURUSD", D("1.08000"), D("1.08000"))
    await sim.place_order(make_order(sl=D("1.07000")))
    sim.set_price("EURUSD", D("1.06000"), D("1.06000"))  # jumps over the SL
    assert (await sim.get_account_info()).balance == D("8000.00")  # not 9000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"sl": D("1.09000")}, "must be below"),
        ({"side": Side.SELL}, "must be above"),
        ({"sl": D("1.080001")}, "multiples"),
        ({"volume": D("0.001")}, "minimum"),
        ({"volume": D("101")}, "maximum"),
        ({"volume": D("0.015")}, "step"),
        ({"symbol": "NOPE"}, "unknown symbol"),
    ],
)
async def test_rejections_explain_why(sim, bad, reason):
    result = await sim.place_order(make_order(**bad))
    assert result.status is OrderStatus.REJECTED
    assert reason in result.reject_reason


@pytest.mark.asyncio
async def test_reject_next_order(sim):
    sim.reject_next_order("market closed")
    order = make_order()
    first = await sim.place_order(order)
    assert (first.status, first.reject_reason) == (OrderStatus.REJECTED, "market closed")
    assert await sim.place_order(order) == first  # the same order stays rejected
    assert (await sim.place_order(make_order())).status is OrderStatus.FILLED


@pytest.mark.asyncio
async def test_lost_reply_does_not_open_a_second_position(sim):
    """The most dangerous case for a copier: filled, but we never heard about it."""
    order = make_order()
    sim.lose_next_order_reply()
    with pytest.raises(ConnectionLost):
        await sim.place_order(order)
    await sim.connect()
    result = await sim.place_order(order)  # send it again to be sure
    assert result.status is OrderStatus.FILLED
    [position] = await sim.get_positions()
    assert position.position_id == result.position_id


@pytest.mark.asyncio
async def test_executed_but_the_answer_takes_too_long(sim):
    order = make_order()
    sim.lose_next_order_reply(disconnect=False)
    with pytest.raises(TimeoutError):
        await sim.place_order(order)
    [position] = await sim.get_positions()  # still connected, and it was executed
    found = await sim.find_by_client_order_id(order.client_order_id)
    assert (found.status, found.position_id) == (OrderStatus.FILLED, position.position_id)


@pytest.mark.asyncio
async def test_rejected_orders_can_be_found_too(sim):
    sim.reject_next_order("market closed")
    order = make_order()
    result = await sim.place_order(order)
    assert await sim.find_by_client_order_id(order.client_order_id) == result


@pytest.mark.asyncio
async def test_reusing_an_id_for_a_different_order_is_an_error(sim):
    order = make_order()
    await sim.place_order(order)
    with pytest.raises(ValueError, match="different order"):
        await sim.place_order(replace(order, volume=D("2")))
    assert len(await sim.get_positions()) == 1


@pytest.mark.asyncio
async def test_stop_loss_works_while_we_are_disconnected(sim):
    await sim.place_order(make_order())
    sim.drop_connection("network down")
    sim.set_price("EURUSD", D("1.07000"), D("1.07010"))
    await sim.connect()
    assert await sim.get_positions() == []
    events = [await read_event(sim) for _ in range(4)]
    assert [type(e) for e in events] == [FillEvent, DisconnectEvent, FillEvent, ReconnectEvent]
    assert events[1].reason == "network down"


@pytest.mark.asyncio
async def test_latency(sim):
    sim.set_latency(0.05)
    loop = asyncio.get_running_loop()
    start = loop.time()
    await sim.get_price("EURUSD")
    assert loop.time() - start >= 0.04


@pytest.mark.asyncio
async def test_connection_lost_while_an_order_is_on_its_way(sim):
    sim.set_latency(0.05)
    task = asyncio.create_task(sim.place_order(make_order()))
    await asyncio.sleep(0.01)
    sim.drop_connection()
    with pytest.raises(ConnectionLost):
        await task
    await sim.connect()
    assert await sim.get_positions() == []  # this one never arrived
