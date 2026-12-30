"""Orders with an unknown outcome: exactly one position, whatever goes wrong."""

import asyncio
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis import ConnectionError as RedisConnectionError
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.connectors.base import ConnectionLost
from app.copier import worker
from app.copier.dispatch import processing_key, queue_key
from app.copier.recovery import UnknownResolver, resolve_unknown, retry_delay
from app.copier.risk import DEFAULT_MAX_AGE, RiskEngine, set_kill_switch
from app.copier.status import TRANSITIONS, IllegalTransitionError, change_status
from app.copier.steps import DbThread, claim_child
from app.copier.worker import AccountWorker, WorkerPool
from app.models import AuditLog, ChildOrder, ChildOrderStatus, MasterOrder, MasterOrderStatus, User
from tests.copier_helpers import actions, add_accounts, children, until, work

# SQLite stores decimals as floats; fine for these tests, real DB is Postgres
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.filterwarnings("ignore:Dialect sqlite:sqlalchemy.exc.SAWarning"),
]

Child, Master = ChildOrderStatus, MasterOrderStatus


@pytest.fixture
def db(file_db):
    return file_db


@pytest.fixture
def account(db):
    return add_accounts(db, "100000")[0]


@pytest.fixture
def broker(registry, account):
    return registry.get(account)


@pytest.fixture
def only(db):
    """The one child order there is, freshly read."""

    def read() -> ChildOrder:
        db.expire_all()
        return db.scalars(select(ChildOrder)).one()

    return read


@pytest.fixture
def resolve(only, account, broker, async_redis, db_thread):
    async def run(**options) -> bool:
        child = only()
        return await resolve_unknown(
            child.id, child.client_order_id, account.id, broker, async_redis, db_thread, **options
        )

    return run


@pytest.fixture
def never_arrives(broker, monkeypatch):
    """The connection breaks before the order reaches the broker. Counts the tries."""
    tries = []

    async def lost(request):
        tries.append(request)
        raise ConnectionLost("gone")

    monkeypatch.setattr(broker, "place_order", lost)
    return tries


# --- the broker has the order ---


@pytest.mark.parametrize("disconnect", [True, False])
async def test_executed_but_answer_lost(
    db, redis, place, account, broker, make_worker, resolve, only, disconnect
):
    broker.lose_next_order_reply(disconnect=disconnect)
    master = await place()
    await work(make_worker, [account])
    assert only().status is Child.UNKNOWN
    db.refresh(master)
    assert master.status is Master.DISPATCHING  # not final

    assert await resolve()
    child = only()
    [position] = await broker.get_positions()  # exactly one
    assert (child.status, child.attempts) == (Child.FILLED, 1)
    assert (child.position_id, child.fill_price) == (position.position_id, position.open_price)
    assert child.broker_order_id
    db.refresh(master)
    assert master.status is Master.COMPLETED
    assert redis.llen(queue_key(account.id)) == 0  # nothing was sent again
    assert actions(db) == ["order.place", "order.sent", "order.unknown", "order.filled"]


async def test_rejected_but_answer_lost(
    db, redis, place, account, broker, make_worker, resolve, only
):
    broker.reject_next_order("market closed")
    broker.lose_next_order_reply()
    await place()
    await work(make_worker, [account])
    assert await resolve()
    assert (only().status, only().reason) == (Child.REJECTED, "market closed")
    assert redis.llen(queue_key(account.id)) == 0
    assert actions(db)[-1] == "order.rejected"


# --- the broker never got it ---


async def test_order_that_never_arrived_is_sent_again_once(
    db, place, account, broker, make_worker, resolve, only, monkeypatch
):
    with monkeypatch.context() as patch:

        async def lost(_request):
            raise ConnectionLost("gone")

        patch.setattr(broker, "place_order", lost)
        await place()
        await work(make_worker, [account])
    key = only().client_order_id

    assert await resolve()
    assert only().status is Child.QUEUED
    await work(make_worker, [account])
    child = only()
    assert (child.status, child.attempts, child.client_order_id) == (Child.FILLED, 2, key)
    [position] = await broker.get_positions()
    assert position.client_order_id == key
    assert actions(db) == [
        "order.place", "order.sent", "order.unknown", "order.requeued", "order.sent",
        "order.filled",
    ]


async def test_too_old_is_not_sent_again(
    db, redis, place, account, never_arrives, make_worker, resolve, only
):
    master = await place()
    await work(make_worker, [account])
    master.created_at = datetime.now(UTC) - timedelta(seconds=31)
    db.commit()
    assert await resolve()
    assert (only().status, only().reason) == (Child.FAILED, "stale")
    assert redis.llen(queue_key(account.id)) == 0
    assert len(never_arrives) == 1
    db.refresh(master)
    assert master.status is Master.FAILED
    assert actions(db)[-1] == "order.failed"


async def test_max_age_is_a_setting(place, account, never_arrives, make_worker, resolve, only):
    await place()
    await work(make_worker, [account])
    assert await resolve(max_age=timedelta(0))
    assert only().reason == "stale"


async def test_gives_up_after_three_attempts(
    db, redis, place, account, never_arrives, make_worker, resolve, only
):
    await place()
    for _ in range(3):
        await work(make_worker, [account])
        assert await resolve()
    child = only()
    assert (child.status, child.reason, child.attempts) == (Child.FAILED, "max_attempts", 3)
    assert len(never_arrives) == 3
    assert len({request.client_order_id for request in never_arrives}) == 1
    assert redis.llen(queue_key(account.id)) == 0
    assert actions(db)[-1] == "order.failed"


async def test_kill_switch_stops_the_retry(
    redis, place, account, never_arrives, make_worker, resolve, only
):
    await place()
    await work(make_worker, [account])
    set_kill_switch(redis, True)
    assert await resolve()
    assert (only().status, only().reason) == (Child.FAILED, "kill switch is on")
    assert redis.llen(queue_key(account.id)) == 0
    assert len(never_arrives) == 1


async def test_kill_switch_does_not_hide_a_filled_order(
    redis, place, account, broker, make_worker, resolve, only
):
    broker.lose_next_order_reply()
    await place()
    await work(make_worker, [account])
    set_kill_switch(redis, True)
    assert await resolve()
    assert only().status is Child.FILLED  # it is open, so we must know about it


async def test_risk_rules_are_checked_before_a_retry(
    db, place, account, never_arrives, make_worker, resolve, only
):
    await place()
    await work(make_worker, [account])
    account.enabled = False
    db.commit()
    assert await resolve()
    assert (only().status, only().reason) == (Child.FAILED, "account is not enabled")


async def test_retry_that_cannot_be_queued_is_given_up(
    place, account, never_arrives, make_worker, resolve, only, async_redis, monkeypatch
):
    await place()
    await work(make_worker, [account])

    async def down(*_args):
        raise RedisConnectionError("down")

    monkeypatch.setattr(async_redis, "lpush", down)
    assert await resolve()
    assert (only().status, only().reason) == (Child.FAILED, "could not be queued")


# --- the broker can't be reached ---


def _unreachable(monkeypatch, broker):
    calls = []

    async def fail():
        calls.append(1)
        raise ConnectionLost("no network")

    monkeypatch.setattr(broker, "connect", fail)
    return calls


async def test_unreachable_broker_stays_unknown(
    db, redis, place, account, broker, make_worker, resolve, only, monkeypatch
):
    broker.lose_next_order_reply()
    master = await place()
    await work(make_worker, [account])
    master.created_at = datetime.now(UTC) - timedelta(hours=1)  # even if it is old by now
    db.commit()
    with monkeypatch.context() as patch:
        _unreachable(patch, broker)
        for _ in range(5):
            assert not await resolve()
    assert (only().status, only().attempts) == (Child.UNKNOWN, 1)
    assert redis.llen(queue_key(account.id)) == 0

    assert await resolve()  # the connection is back
    assert only().status is Child.FILLED


async def test_slow_broker_stays_unknown(place, account, broker, make_worker, resolve, only):
    broker.lose_next_order_reply(disconnect=False)
    await place()
    await work(make_worker, [account])
    broker.set_latency(5)
    assert not await resolve(timeout=0.05)
    assert only().status is Child.UNKNOWN


async def test_delay_grows():
    assert [retry_delay(n) for n in (1, 2, 3, 4, 5, 6, 5000)] == [1, 2, 4, 8, 15, 15, 15]


async def test_background_loop_waits_between_tries(
    place, account, broker, make_worker, registry, async_redis, db_thread, only, monkeypatch
):
    broker.lose_next_order_reply()
    await place()
    await work(make_worker, [account])
    resolver = UnknownResolver(registry, async_redis, db_thread, poll_seconds=0.01)
    calls = _unreachable(monkeypatch, broker)
    stop = asyncio.Event()
    task = asyncio.create_task(resolver.run(stop))
    await asyncio.sleep(0.5)  # about 50 rounds, but the second try is only due after 1 second
    stop.set()
    await task
    assert len(calls) == 1
    assert only().status is Child.UNKNOWN


# --- crashes ---


@pytest.mark.parametrize("crash_in", ["claim_child", "save_result"])
async def test_crash_recovery_from_the_processing_list(
    redis, place, account, broker, make_worker, resolve, only, monkeypatch, crash_in
):
    """claim_child: before anything was sent. save_result: after the order was filled."""
    await place()

    def crash(*_args):
        raise RuntimeError("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(worker, crash_in, crash)
        with pytest.raises(RuntimeError):
            await make_worker(account).run_once(0.05)
    assert redis.lrange(processing_key(account.id), 0, -1) == [str(only().id).encode()]
    already_open = len(await broker.get_positions())

    await make_worker(account).recover()  # what a new worker does first
    assert only().status is Child.UNKNOWN
    assert len(await broker.get_positions()) == already_open  # nothing was sent directly
    assert redis.exists(processing_key(account.id)) == 0

    assert await resolve()
    if only().status is Child.QUEUED:
        await work(make_worker, [account])
    assert only().status is Child.FILLED
    assert len(await broker.get_positions()) == 1


async def test_recovery_leaves_waiting_orders_in_the_queue(
    redis, place, account, make_worker, only
):
    await place()
    await make_worker(account).recover()
    assert only().status is Child.QUEUED
    assert redis.llen(queue_key(account.id)) == 1


async def test_order_lost_by_redis_is_found_in_the_database(
    redis, place, account, make_worker, resolve, only
):
    await place()
    redis.flushall()
    await make_worker(account).recover()
    assert await resolve()
    await work(make_worker, [account])
    assert only().status is Child.FILLED


# --- everything together ---


async def test_pool_settles_unknown_orders_by_itself(
    db, place, account, broker, registry, async_redis, factory
):
    broker.lose_next_order_reply()
    pool = WorkerPool(registry, async_redis, factory, supervise_seconds=0.05)
    task = asyncio.create_task(pool.run())
    master = await place()
    await until(lambda: children(db, master)[0].status is Child.FILLED)
    pool.stop()
    await asyncio.wait_for(task, 10)
    assert len(await broker.get_positions()) == 1


async def test_same_child_many_times_at_once(
    redis, place, account, broker, make_worker, async_redis, only
):
    await place()
    child_id = only().id
    redis.lpush(queue_key(account.id), *[child_id] * 49)
    broker.set_latency(0.01)
    await asyncio.gather(*(make_worker(account).run_once(0.05) for _ in range(50)))
    assert (only().status, only().attempts) == (Child.FILLED, 1)
    assert len(await broker.get_positions()) == 1


async def test_stress_on_real_postgres(pg_engine, async_redis, redis, registry, monkeypatch):
    """Each worker and resolver has its own database connection, so they really collide.
    Replies get lost, orders don't arrive, and every order is queued several times."""
    make_session = sessionmaker(pg_engine, expire_on_commit=False)
    with make_session() as session:
        user = User(email="me@example.com", password_hash="x")
        session.add(user)
        [account] = add_accounts(session, "100000")  # also saves the user
        masters = [
            MasterOrder(user_id=user.id, request_key=f"key-{n}", symbol="EURUSD",
                        side="buy", sl=Decimal("1.08"), created_at=datetime.now(UTC))
            for n in range(20)
        ]
        session.add_all(masters)
        session.flush()
        copies = [
            ChildOrder(master_id=m.id, account_id=account.id, client_order_id=f"child-{m.id}",
                       volume=Decimal("0.01"), sl=m.sl, status=Child.QUEUED,
                       created_at=datetime.now(UTC))
            for m in masters
        ]
        session.add_all(copies)
        session.commit()
        for copy in copies:
            redis.lpush(queue_key(account.id), *[copy.id] * 5)

    broker = registry.get(account)
    rng = random.Random(27)  # noqa: S311 - always the same bad luck
    real, sent = broker.place_order, {}

    async def unreliable(request):
        sent[request.client_order_id] = sent.get(request.client_order_id, 0) + 1
        luck = rng.random()
        if sent[request.client_order_id] < 3 and luck < 0.3:
            raise ConnectionLost("never arrived")
        result = await real(request)
        if luck < 0.6:
            raise TimeoutError("executed, but the answer got lost")
        return result

    monkeypatch.setattr(broker, "place_order", unreliable)
    threads = [DbThread(make_session) for _ in range(8)]
    stop = asyncio.Event()

    async def keep_working(thread):
        runner = AccountWorker(account.id, broker, async_redis, thread)
        while not stop.is_set():
            await runner.run_once(0.05)

    await broker.connect()
    tasks = [asyncio.create_task(keep_working(thread)) for thread in threads[:4]]
    tasks += [
        asyncio.create_task(
            UnknownResolver(registry, async_redis, thread, poll_seconds=0.01).run(stop)
        )
        for thread in threads[4:]
    ]

    def all_done():
        with make_session() as session:
            return set(session.scalars(select(ChildOrder.status))) == {Child.FILLED}

    try:
        await until(all_done)
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        for thread in threads:
            thread.close()

    positions = await broker.get_positions()
    assert len(positions) == 20
    assert len({p.client_order_id for p in positions}) == 20
    with make_session() as session:
        rows = session.execute(select(ChildOrder.client_order_id, ChildOrder.attempts))
        attempts = dict(rows.all())
        assert attempts == sent  # every single send was counted
        assert max(attempts.values()) > 1  # some really were sent again
        assert set(session.scalars(select(MasterOrder.status))) == {Master.COMPLETED}
        filled = session.scalars(select(AuditLog).where(AuditLog.action == "order.filled")).all()
        assert len(filled) == 20


# --- the table of allowed steps ---


async def test_transitions():
    assert set(TRANSITIONS) == set(Child)
    assert TRANSITIONS[Child.UNKNOWN] == {
        Child.FILLED, Child.REJECTED, Child.QUEUED, Child.FAILED,
    }
    child = ChildOrder(status=Child.UNKNOWN)
    with pytest.raises(IllegalTransitionError):
        change_status(child, Child.SENT)  # never straight back to sending
    for final in (Child.BLOCKED, Child.REJECTED, Child.FAILED, Child.CLOSED):
        assert TRANSITIONS[final] == set()


async def test_unknown_order_cannot_be_claimed(place, account, factory, only, db):
    await place()
    only().status = Child.UNKNOWN
    db.commit()
    claimed = claim_child(factory, only().id, account.id, RiskEngine(), False, DEFAULT_MAX_AGE)
    assert claimed is None
