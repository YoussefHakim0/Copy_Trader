"""From one trade to filled orders on every account, with simulated brokers."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from redis import ConnectionError as RedisConnectionError
from sqlalchemy import func, select

from app.api.orders import _registry
from app.connectors.base import BrokerError
from app.connectors.registry import get_registry
from app.copier import dispatch
from app.copier.dispatch import (
    NoAccountsError,
    TradeRequest,
    create_master_order,
    processing_key,
    queue_key,
)
from app.copier.quotes import fetch_quotes
from app.copier.risk import (
    KILL_SWITCH_KEY,
    RiskEngine,
    is_kill_switch_on,
    set_kill_switch,
)
from app.copier.status import master_status_from
from app.copier.worker import LOCK_KEY, AlreadyRunningError, WorkerPool
from app.main import app
from app.models import (
    AuditLog,
    ChildOrderStatus,
    MasterOrder,
    MasterOrderStatus,
    OrderSide,
    SizingMode,
)
from tests.copier_helpers import SL, D, actions, add_accounts, children, until, work
from tests.helpers import make_settings

# SQLite stores decimals as floats; fine for these tests, real DB is Postgres
pytestmark = pytest.mark.filterwarnings("ignore:Dialect sqlite:sqlalchemy.exc.SAWarning")

Child, Master = ChildOrderStatus, MasterOrderStatus



@pytest.fixture
def db(file_db):
    return file_db


# --- dispatch ---


@pytest.mark.asyncio
async def test_three_accounts_get_three_correct_sizes(db, redis, place):
    accounts = add_accounts(db, "100000", "50000", "12345")
    master = await place()
    copies = children(db, master)
    # 1% of the balance / 200 USD per lot: 1000/200, 500/200, 123.45/200 = 0.617 -> 0.61
    assert [c.volume for c in copies] == [D("5"), D("2.5"), D("0.61")]
    assert [c.risk_amount for c in copies] == [D("1000"), D("500"), D("122")]
    assert [c.status for c in copies] == [Child.QUEUED] * 3
    assert len({c.client_order_id for c in copies}) == 3
    assert master.status is Master.DISPATCHING
    for account, copy in zip(accounts, copies, strict=True):
        assert redis.lrange(queue_key(account.id), 0, -1) == [str(copy.id).encode()]
    assert actions(db) == ["order.place"]


@pytest.mark.asyncio
async def test_account_setting_and_override(db, place):
    add_accounts(db, "100000")
    add_accounts(db, "100000", sizing_mode=SizingMode.FIXED, sizing_value=D("0.3"))
    normal = children(db, await place())
    assert [c.volume for c in normal] == [D("5"), D("0.3")]
    override = {"sizing_mode": SizingMode.MULTIPLIER, "sizing_value": D("0.5")}
    changed = children(db, await place(**override, volume=D("2")))
    assert [(c.volume, c.sizing_mode) for c in changed] == [(D("1"), SizingMode.MULTIPLIER)] * 2


@pytest.mark.asyncio
async def test_disabled_and_too_small_accounts_are_blocked(db, redis, place):
    [disabled] = add_accounts(db, "100000", enabled=False)
    [small, good] = add_accounts(db, "100", "100000")
    copies = children(db, await place())
    assert [(c.status, c.reason) for c in copies] == [
        (Child.BLOCKED, "account is not enabled"),
        (Child.BLOCKED, "below minimum volume of 0.01"),
        (Child.QUEUED, None),
    ]
    assert redis.exists(queue_key(disabled.id), queue_key(small.id)) == 0
    assert redis.llen(queue_key(good.id)) == 1
    blocked = db.scalars(select(AuditLog).where(AuditLog.action == "order.blocked")).all()
    assert [e.details["reason"] for e in blocked] == [
        "account is not enabled", "below minimum volume of 0.01",
    ]


@pytest.mark.asyncio
async def test_kill_switch_blocks_everything(db, redis, place):
    accounts = add_accounts(db, "100000", "50000")
    set_kill_switch(redis, True)
    master = await place()
    assert [c.reason for c in children(db, master)] == ["kill switch is on"] * 2
    assert master.status is Master.FAILED
    assert redis.exists(*(queue_key(a.id) for a in accounts)) == 0


@pytest.mark.parametrize(
    ("value", "on"), [(None, False), ("0", False), ("1", True), ("broken", True), ("", True)]
)
def test_unclear_kill_switch_counts_as_on(redis, value, on):
    if value is not None:
        redis.set(KILL_SWITCH_KEY, value)
    assert is_kill_switch_on(redis) is on


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"sl": D("1.09000")}, "must be below the entry price"),
        ({"side": OrderSide.SELL}, "must be above the entry price"),
        ({"symbol": "NOPE"}, "no price from the broker: unknown symbol NOPE"),
        (
            {"sizing_mode": SizingMode.MULTIPLIER, "sizing_value": D("1")},
            "master_volume is required",
        ),
    ],
)
async def test_orders_that_cannot_be_sized_are_blocked(db, place, bad, reason):
    add_accounts(db, "100000")
    [copy] = children(db, await place(**bad))
    assert copy.status is Child.BLOCKED
    assert reason in copy.reason


@pytest.mark.asyncio
async def test_same_request_key_creates_one_master(db, redis, place, monkeypatch):
    [account] = add_accounts(db, "100000")
    first = await place(request_key="double-click")
    assert (await place(request_key="double-click")).id == first.id
    # At the same moment: the second click doesn't see the first one until it saves
    first_id, real, calls = first.id, dispatch._find_master, []

    def blind_once(*args):
        calls.append(1)
        return None if len(calls) == 1 else real(*args)

    monkeypatch.setattr(dispatch, "_find_master", blind_once)
    assert (await place(request_key="double-click")).id == first_id
    assert db.scalar(select(func.count()).select_from(MasterOrder)) == 1
    assert redis.llen(queue_key(account.id)) == 1


@pytest.mark.asyncio
async def test_no_accounts(place):
    with pytest.raises(NoAccountsError):
        await place()


@pytest.mark.asyncio
async def test_orders_that_cannot_be_queued_are_given_up(db, redis, place, monkeypatch):
    add_accounts(db, "100000")

    def down(*_args, **_kwargs):
        raise RedisConnectionError("down")

    monkeypatch.setattr(redis, "pipeline", down)
    master = await place()
    [copy] = children(db, master)
    assert (copy.status, copy.reason) == (Child.FAILED, "could not be queued")
    assert master.status is Master.FAILED


# --- risk engine ---


@pytest.mark.asyncio
async def test_crashing_rule_blocks_the_order(db, redis, registry, owner):
    accounts = add_accounts(db, "100000")

    def broken_rule(_child, _account, _ctx):
        raise ZeroDivisionError

    quotes = await fetch_quotes(registry, accounts, "EURUSD")
    request = TradeRequest(request_key="k", symbol="EURUSD", side=OrderSide.BUY, sl=SL)
    master, _ = create_master_order(
        db, owner, request, redis=redis, get_quotes=lambda *_: quotes,
        engine=RiskEngine([broken_rule]),
    )
    [copy] = children(db, master)
    assert copy.status is Child.BLOCKED
    assert "broken_rule" in copy.reason


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([Child.FILLED, Child.FILLED], Master.COMPLETED),
        ([Child.FILLED, Child.CLOSED, Child.BLOCKED], Master.COMPLETED),
        ([Child.FILLED, Child.SENT, Child.REJECTED], Master.DISPATCHING),
        ([Child.FILLED, Child.REJECTED], Master.PARTIALLY_FAILED),
        ([Child.FILLED, Child.FAILED], Master.PARTIALLY_FAILED),
        ([Child.REJECTED, Child.FAILED], Master.FAILED),
        ([Child.BLOCKED], Master.FAILED),
    ],
)
def test_master_status(statuses, expected):
    assert master_status_from(statuses) is expected


# --- worker ---


@pytest.mark.asyncio
async def test_workers_fill_the_orders(db, redis, registry, place, make_worker):
    accounts = add_accounts(db, "100000", "50000")
    master = await place(tp=D("1.09000"))
    await work(make_worker, accounts[:1])
    db.refresh(master)
    assert master.status is Master.DISPATCHING  # one is still waiting
    await work(make_worker, accounts[1:])

    copies = children(db, master)
    assert master.status is Master.COMPLETED
    for account, copy in zip(accounts, copies, strict=True):
        [position] = await registry.get(account).get_positions()
        assert position.client_order_id == copy.client_order_id
        assert (position.volume, position.sl, position.tp) == (copy.volume, SL, D("1.09"))
        assert (copy.status, copy.attempts) == (Child.FILLED, 1)
        assert (copy.position_id, copy.fill_price) == (position.position_id, D("1.08510"))
        assert copy.broker_order_id
        assert copy.sent_at
        assert copy.filled_at
        assert redis.exists(queue_key(account.id), processing_key(account.id)) == 0
    assert actions(db) == ["order.place", *["order.sent", "order.filled"] * 2]


@pytest.mark.asyncio
async def test_rejection_gives_partially_failed(db, registry, place, make_worker):
    accounts = add_accounts(db, "100000", "50000")
    registry.get(accounts[1]).reject_next_order("market closed")
    master = await place()
    await work(make_worker, accounts)
    copies = children(db, master)
    assert [(c.status, c.reason) for c in copies] == [
        (Child.FILLED, None), (Child.REJECTED, "market closed"),
    ]
    assert master.status is Master.PARTIALLY_FAILED
    assert actions(db)[-1] == "order.rejected"


@pytest.mark.asyncio
async def test_kill_switch_stops_orders_that_are_already_waiting(
    db, redis, registry, place, make_worker
):
    accounts = add_accounts(db, "100000")
    master = await place()
    set_kill_switch(redis, True)
    await work(make_worker, accounts)
    [copy] = children(db, master)
    assert (copy.status, copy.reason, copy.attempts) == (Child.BLOCKED, "kill switch is on", 0)
    assert await registry.get(accounts[0]).get_positions() == []


@pytest.mark.asyncio
async def test_old_orders_are_not_sent_any_more(db, registry, place, make_worker):
    accounts = add_accounts(db, "100000")
    master = await place()
    [copy] = children(db, master)
    copy.created_at = datetime.now(UTC) - timedelta(seconds=31)
    db.commit()
    await work(make_worker, accounts)
    [copy] = children(db, master)
    assert copy.status is Child.BLOCKED
    assert "expired" in copy.reason
    assert await registry.get(accounts[0]).get_positions() == []


@pytest.mark.asyncio
async def test_order_that_is_not_queued_any_more_is_left_alone(
    db, redis, registry, place, make_worker
):
    accounts = add_accounts(db, "100000")
    master = await place()
    await work(make_worker, accounts)
    [copy] = children(db, master)
    redis.lpush(queue_key(accounts[0].id), copy.id)  # the same id a second time
    await work(make_worker, accounts)
    [copy] = children(db, master)
    assert (copy.status, copy.attempts) == (Child.FILLED, 1)
    assert len(await registry.get(accounts[0]).get_positions()) == 1


# --- all workers together ---


@pytest.mark.asyncio
async def test_pool_serves_all_accounts_and_stops_cleanly(
    db, redis, registry, place, factory, async_redis
):
    add_accounts(db, "100000", "50000")
    pool = WorkerPool(registry, async_redis, factory, supervise_seconds=0.05)
    task = asyncio.create_task(pool.run())
    await until(lambda: len(pool._tasks) == 2)
    with pytest.raises(AlreadyRunningError):
        await WorkerPool(registry, async_redis, factory).run()

    add_accounts(db, "10000")  # enabled while the workers are running
    await until(lambda: len(pool._tasks) == 3)
    master = await place()
    await until(lambda: all(c.status is Child.FILLED for c in children(db, master)))

    pool.stop()
    await asyncio.wait_for(task, 10)
    assert not redis.exists(LOCK_KEY)


@pytest.mark.asyncio
async def test_pool_finishes_a_started_order_when_cancelled(
    db, registry, place, factory, async_redis
):
    [account] = add_accounts(db, "100000")
    master = await place()
    registry.get(account).set_latency(0.3)
    task = asyncio.create_task(WorkerPool(registry, async_redis, factory).run())
    await until(lambda: children(db, master)[0].status is Child.SENT)
    task.cancel()  # Ctrl+C
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children(db, master)[0].status is Child.FILLED


def test_no_simulated_broker_in_prod(monkeypatch):
    settings = make_settings(app_env="prod", cookie_secure=True)
    monkeypatch.setattr("app.connectors.registry.get_settings", lambda: settings)
    with pytest.raises(BrokerError):
        get_registry.__wrapped__()


# --- API ---

ORDER = {"request_key": "request-0001", "symbol": "EURUSD", "side": "buy", "sl": "1.08310"}


@pytest.fixture
def api(logged_in, registry):
    app.dependency_overrides[_registry] = lambda: registry
    return logged_in


def test_api_places_and_shows_an_order(api, db, redis):
    add_accounts(db, "100000")
    add_accounts(db, "50000", enabled=False)
    response = api.post("/orders", json=ORDER)
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "dispatching"
    first, second = order["children"]
    assert (first["account_label"], first["status"]) == ("HS 1", "queued")
    assert (D(first["volume"]), D(first["risk_amount"])) == (D("5"), D("1000"))
    assert (second["status"], second["reason"]) == ("blocked", "account is not enabled")

    again = api.post("/orders", json=ORDER)
    assert (again.status_code, again.json()["id"]) == (200, order["id"])
    assert redis.llen(queue_key(1)) == 1
    shown = api.get(f"/orders/{order['id']}")
    assert shown.status_code == 200
    assert [c["status"] for c in shown.json()["children"]] == ["queued", "blocked"]
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "order.place")).one()
    assert (entry.actor, entry.ip) == ("user:1", "203.0.113.7")


@pytest.mark.parametrize(
    "bad",
    [
        {"sl": None},
        {"sl": "0"},
        {"sl": "NaN"},
        {"sl": 1.0831},  # a JSON number: could be rounded on the way
        {"tp": "1.07"},
        {"side": "hold"},
        {"symbol": "EUR USD"},
        {"request_key": "short"},
        {"sizing_mode": "fixed"},
        {"stop_loss": "1.07"},  # unknown field
    ],
)
def test_api_refuses_bad_orders(api, db, bad):
    add_accounts(db, "100000")
    assert api.post("/orders", json=ORDER | bad).status_code == 422
    assert db.scalar(select(func.count()).select_from(MasterOrder)) == 0


def test_api_order_without_stop_loss(api):
    order = {name: value for name, value in ORDER.items() if name != "sl"}
    assert api.post("/orders", json=order).status_code == 422


def test_api_needs_session_and_csrf_header(client, db, secret):
    assert client.post("/orders", json=ORDER).status_code == 401
    assert client.get("/orders/1").status_code == 401
    del client.headers["X-Requested-With"]
    assert client.post("/orders", json=ORDER).status_code == 403


def test_api_unknown_order_and_no_accounts(api):
    assert api.get("/orders/1").status_code == 404
    assert api.get("/orders/99999999999").status_code == 422
    assert api.post("/orders", json=ORDER).status_code == 409
