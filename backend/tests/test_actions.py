"""Changing and closing open trades on every account, with simulated brokers."""

import asyncio
import random
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from redis import ConnectionError as RedisConnectionError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.api.orders import _registry
from app.connectors.base import ConnectionLost, OrderRequest
from app.connectors.simulated import DEFAULT_SYMBOLS
from app.copier import actions, worker
from app.copier.action_steps import Wait, mark_action_unknown, settle_unknown_action
from app.copier.actions import (
    CloseRequest,
    ModifyRequest,
    OrderNotFoundError,
    RequestKeyReusedError,
    create_master_action,
)
from app.copier.dispatch import action_item, parse_item, processing_key, queue_key
from app.copier.quotes import fetch_quotes
from app.copier.recovery import UnknownResolver, resolve_unknown, resolve_unknown_action
from app.copier.risk import set_kill_switch
from app.copier.sizing import close_volume
from app.copier.status import (
    ACTION_TRANSITIONS,
    NOT_FILLED_YET,
    IllegalTransitionError,
    action_status_from,
    change_action_status,
)
from app.copier.steps import DbThread, find_accounts_to_serve
from app.copier.worker import AccountWorker, WorkerPool
from app.main import app
from app.models import (
    ActionKind,
    AuditLog,
    ChildAction,
    ChildActionStatus,
    ChildOrder,
    ChildOrderStatus,
    MasterAction,
    MasterActionStatus,
    MasterOrder,
    MasterOrderStatus,
    OrderSide,
    User,
)
from tests.copier_helpers import SL, D, add_accounts, children, until, work
from tests.copier_helpers import actions as audit_actions

pytestmark = pytest.mark.filterwarnings("ignore:Dialect sqlite:sqlalchemy.exc.SAWarning")

Part, Child, Action = ChildActionStatus, ChildOrderStatus, MasterActionStatus
NEW_SL = D("1.08400")
HALF = D("0.5")


@pytest.fixture
def db(file_db):
    return file_db


@pytest.fixture
def act(db, redis, registry, owner):
    """Modify or close a trade, like the API does."""
    count = 0

    async def run(master, *, sl=None, fraction=None, key=None, **options):
        nonlocal count
        count += 1
        key = key or f"action-{count}"
        if sl is not None:
            request = ModifyRequest(request_key=key, sl=sl, **options)
        else:
            request = CloseRequest(request_key=key, fraction=fraction or D(1))
        accounts = [c.account for c in children(db, master)]
        quotes = await fetch_quotes(registry, accounts, master.symbol)
        action, _ = create_master_action(
            db, owner, master.id, request, redis=redis, get_quotes=lambda *_: quotes
        )
        return action

    return run


@pytest.fixture
def parts(db):
    def read(action):
        db.expire_all()
        return db.scalars(
            select(ChildAction).where(ChildAction.action_id == action.id).order_by(ChildAction.id)
        ).all()

    return read


@pytest.fixture
def resolve(db, registry, async_redis, db_thread):
    async def run(part, **options):
        child = part.child
        return await resolve_unknown_action(
            part.id, child.position_id, child.account_id, registry.get(child.account),
            async_redis, db_thread, **options,
        )

    return run


@pytest_asyncio.fixture
async def opened(db, place, make_worker):
    """One account with 5 lots open."""
    accounts = add_accounts(db, "100000")
    master = await place()
    await work(make_worker, accounts)
    return master


@pytest.fixture
def account(db, opened):
    return children(db, opened)[0].account


@pytest.fixture
def broker(registry, account):
    return registry.get(account)


# --- moving the SL and TP ---


@pytest.mark.asyncio
async def test_stop_loss_moves_on_all_accounts(db, registry, place, make_worker, act, parts):
    accounts = add_accounts(db, "100000", "50000", "10000")
    master = await place(tp=D("1.09000"))
    await work(make_worker, accounts)
    action = await act(master, sl=NEW_SL)
    assert action.status is Action.DISPATCHING
    assert [p.idempotency_key for p in parts(action)] == [
        f"{action.id}:{c.id}" for c in children(db, master)
    ]
    await work(make_worker, accounts)
    for account, child in zip(accounts, children(db, master), strict=True):
        [position] = await registry.get(account).get_positions()
        assert (position.sl, position.tp) == (NEW_SL, D("1.09"))  # the TP stays
        assert (child.sl, child.tp, child.status) == (NEW_SL, D("1.09"), Child.FILLED)
    assert [(p.status, p.attempts) for p in parts(action)] == [(Part.DONE, 1)] * 3
    db.refresh(action)
    assert action.status is Action.COMPLETED
    db.refresh(master)
    assert master.sl == SL  # the original trade stays as it was placed
    events = audit_actions(db)
    assert events.count("order.modify") == 1
    assert events.count("order.modify.done") == 3


@pytest.mark.asyncio
async def test_take_profit_can_be_set_and_removed(
    db, opened, account, broker, make_worker, act
):
    await act(opened, sl=NEW_SL, tp=D("1.09500"))
    await work(make_worker, [account])
    assert (await broker.get_positions())[0].tp == D("1.095")
    await act(opened, sl=NEW_SL, remove_tp=True)
    await work(make_worker, [account])
    assert (await broker.get_positions())[0].tp is None
    assert children(db, opened)[0].tp is None


@pytest.mark.asyncio
async def test_stop_loss_cannot_be_removed(db, opened):
    with pytest.raises(ValueError, match="can't be removed"):
        ModifyRequest(request_key="k", sl=None)
    for bad in (D(0), D(-1)):
        with pytest.raises(ValueError, match="greater than 0"):
            ModifyRequest(request_key="k", sl=bad)
    [child] = children(db, opened)
    child.sl = None
    with pytest.raises(IntegrityError):  # the database refuses it too
        db.commit()
    db.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"sl": D("1.08500")}, "stop loss of a buy must be below the price of 1.08500"),
        ({"sl": D("1.09")}, "stop loss of a buy must be below"),
        ({"sl": NEW_SL, "tp": D("1.08450")}, "take profit of a buy must be above"),
    ],
)
async def test_wrong_side_is_refused(
    db, redis, opened, account, broker, act, parts, change, reason
):
    action = await act(opened, **change)
    [part] = parts(action)
    assert part.status is Part.FAILED
    assert reason in part.reason
    assert action.status is Action.FAILED
    assert redis.llen(queue_key(account.id)) == 0
    assert (await broker.get_positions())[0].sl == SL
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "order.modify.failed")).one()
    assert entry.result == "denied"


@pytest.mark.asyncio
async def test_wrong_side_of_a_sell(db, place, make_worker, act, parts):
    accounts = add_accounts(db, "100000")
    master = await place(side="sell", sl=D("1.087"))
    await work(make_worker, accounts)
    assert "must be above the price of 1.08510" in parts(await act(master, sl=D("1.085")))[0].reason
    good = await act(master, sl=D("1.086"))
    await work(make_worker, accounts)
    assert parts(good)[0].status is Part.DONE


@pytest.mark.asyncio
async def test_price_is_checked_again_before_sending(
    opened, account, broker, make_worker, act, parts
):
    action = await act(opened, sl=NEW_SL)
    broker.set_price("EURUSD", D("1.08350"), D("1.08360"))  # fell below the new SL
    await work(make_worker, [account])
    [part] = parts(action)
    assert (part.status, part.attempts) == (Part.FAILED, 0)
    assert (await broker.get_positions())[0].sl == SL


@pytest.mark.asyncio
async def test_old_change_is_not_sent(db, opened, account, broker, make_worker, act, parts):
    action = await act(opened, sl=NEW_SL)
    action.created_at = datetime.now(UTC) - timedelta(seconds=31)
    db.commit()
    await work(make_worker, [account])
    assert "expired" in parts(action)[0].reason
    assert (await broker.get_positions())[0].sl == SL


# --- closing ---


@pytest.mark.parametrize(
    ("symbol", "volume", "fraction", "closed", "why"),
    [
        ("EURUSD", "1", "0.5", "0.5", ""),
        ("EURUSD", "0.05", "0.5", "0.03", ""),  # 0.025 rounds up
        ("EURUSD", "0.61", "0.5", "0.31", ""),
        ("US30", "0.3", "0.5", "0.2", ""),  # its smallest step is 0.1
        ("EURUSD", "1", "0.0001", "0.01", ""),
        ("EURUSD", "1", "0.3333", "0.34", ""),
        ("EURUSD", "0.02", "0.9", "0.02", "closed everything"),
        ("EURUSD", "0.01", "0.5", "0.01", "closed everything"),
        ("US30", "0.1", "0.1", "0.1", "closed everything"),
        ("EURUSD", "0.07", "1", "0.07", ""),
    ],
)
def test_close_volume(symbol, volume, fraction, closed, why):
    spec = next(s for s in DEFAULT_SYMBOLS if s.symbol == symbol)
    result, reason = close_volume(D(volume), D(fraction), spec)
    assert result == D(closed)
    assert why in reason
    assert bool(why) is bool(reason)


def test_rest_below_the_minimum_closes_everything():
    from dataclasses import replace

    spec = replace(DEFAULT_SYMBOLS[0], volume_min=D("0.1"))
    assert close_volume(D("0.15"), D("0.5"), spec) == (
        D("0.15"),
        "closed everything: the remaining 0.05 lots would be below the minimum of 0.1",
    )
    for bad in (D(0), D("1.01"), D(-1)):
        with pytest.raises(ValueError):
            close_volume(D(1), bad, spec)


@pytest.mark.asyncio
async def test_half_close_rounds_up_per_account(
    db, registry, place, make_worker, act, parts
):
    accounts = add_accounts(db, "100000", "12345", "200")  # 5, 0.61 and 0.01 lots
    master = await place()
    await work(make_worker, accounts)
    action = await act(master, fraction=HALF)
    assert action.kind is ActionKind.PARTIAL_CLOSE
    await work(make_worker, accounts)
    big, odd, tiny = children(db, master)
    assert [(c.status, c.volume) for c in (big, odd)] == [
        (Child.FILLED, D("2.5")), (Child.FILLED, D("0.30")),  # 0.31 of 0.61 was closed
    ]
    assert tiny.status is Child.CLOSED
    assert tiny.closed_at
    assert "closed everything" in parts(action)[2].reason
    assert [len(await registry.get(a).get_positions()) for a in accounts] == [1, 1, 0]
    assert parts(action)[1].result["volume_after"] == "0.3"
    db.refresh(action)
    assert action.status is Action.COMPLETED


@pytest.mark.asyncio
async def test_close_works_with_the_kill_switch_on(
    db, redis, opened, account, broker, make_worker, act, parts
):
    set_kill_switch(redis, True)
    moved = await act(opened, sl=NEW_SL)
    closed = await act(opened)
    await work(make_worker, [account, account])
    assert [parts(a)[0].status for a in (moved, closed)] == [Part.DONE] * 2
    assert await broker.get_positions() == []
    [child] = children(db, opened)
    assert (child.status, child.sl) == (Child.CLOSED, NEW_SL)
    db.refresh(opened)
    assert opened.status is MasterOrderStatus.COMPLETED
    assert audit_actions(db)[-1] == "order.close.done"


@pytest.mark.asyncio
async def test_close_works_without_a_price(db, redis, opened, account, owner, make_worker, parts):
    def no_quotes(*_args):
        raise AssertionError("closing must not need a price here")

    action, _ = create_master_action(
        db, owner, opened.id, CloseRequest(request_key="k"), redis=redis, get_quotes=no_quotes
    )
    await work(make_worker, [account])
    assert parts(action)[0].status is Part.DONE


@pytest.mark.asyncio
async def test_disabled_account_can_still_close(
    db, factory, opened, account, registry, async_redis, act
):
    account.enabled = False
    db.commit()
    assert [a.id for a in find_accounts_to_serve(factory)] == [account.id]
    pool = WorkerPool(registry, async_redis, factory, supervise_seconds=0.05)
    task = asyncio.create_task(pool.run())
    await act(opened)
    await until(lambda: children(db, opened)[0].status is Child.CLOSED)
    pool.stop()
    await asyncio.wait_for(task, 10)
    assert find_accounts_to_serve(factory) == []


@pytest.mark.asyncio
async def test_position_closed_by_its_stop_loss(
    db, opened, account, broker, make_worker, act, parts
):
    broker.set_price("EURUSD", D("1.08"), D("1.0801"))
    action = await act(opened)
    await work(make_worker, [account])
    assert (parts(action)[0].status, parts(action)[0].reason) == (
        Part.SKIPPED, "position is already closed",
    )
    assert children(db, opened)[0].status is Child.CLOSED


@pytest.mark.asyncio
async def test_stop_loss_hit_just_before_the_close(
    db, opened, account, broker, make_worker, act, parts, monkeypatch
):
    action = await act(opened)
    real = broker.close_position

    async def too_late(*args):
        broker.set_price("EURUSD", D("1.08"), D("1.0801"))
        return await real(*args)

    monkeypatch.setattr(broker, "close_position", too_late)
    await work(make_worker, [account])
    assert parts(action)[0].status is Part.SKIPPED
    assert children(db, opened)[0].status is Child.CLOSED


@pytest.mark.asyncio
async def test_refused_by_the_broker(db, opened, account, broker, make_worker, act, parts):
    action = await act(opened, sl=D("1.084005"))  # not a multiple of the tick size
    await work(make_worker, [account])
    [part] = parts(action)
    assert part.status is Part.FAILED
    assert "multiples" in part.reason
    assert (children(db, opened)[0].status, children(db, opened)[0].sl) == (Child.FILLED, SL)


# --- who takes part, and double-clicks ---


@pytest.mark.asyncio
async def test_other_copies_are_skipped_with_a_reason(
    db, registry, place, make_worker, act, parts
):
    add_accounts(db, "100000", enabled=False)
    [refused, good, waiting] = add_accounts(db, "100000", "100000", "100000")
    registry.get(refused).reject_next_order("market closed")
    master = await place()
    await work(make_worker, [refused, good])
    action = await act(master, sl=NEW_SL)
    await work(make_worker, [good])
    assert [(p.status, p.reason) for p in parts(action)] == [
        (Part.SKIPPED, "no open position: the order was blocked"),
        (Part.SKIPPED, "no open position: the order was rejected"),
        (Part.DONE, None),
        (Part.SKIPPED, NOT_FILLED_YET),
    ]
    db.refresh(action)
    assert action.status is Action.PARTIALLY_FAILED  # one account may still get the trade
    assert audit_actions(db).count("order.modify.skipped") == 3
    await work(make_worker, [waiting])


@pytest.mark.asyncio
async def test_same_request_key_is_one_action(
    db, redis, opened, account, broker, make_worker, act, monkeypatch
):
    first = await act(opened, fraction=HALF, key="double")
    assert (await act(opened, fraction=HALF, key="double")).id == first.id
    first_id, real, calls = first.id, actions._find_action, []

    def blind_once(*args):  # at the same moment: the first click isn't visible yet
        calls.append(1)
        return None if len(calls) == 1 else real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(actions, "_find_action", blind_once)
        assert (await act(opened, fraction=HALF, key="double")).id == first_id
    assert db.scalar(select(func.count()).select_from(MasterAction)) == 1
    assert redis.llen(queue_key(account.id)) == 1
    with pytest.raises(RequestKeyReusedError):
        await act(opened, key="double")  # a full close is something else
    await work(make_worker, [account])
    assert (await broker.get_positions())[0].volume == D("2.5")


@pytest.mark.asyncio
async def test_only_your_own_orders(db, redis, opened):
    other = User(email="other@example.com", password_hash="x")
    db.add(other)
    db.commit()
    for user, order_id in ((other, opened.id), (db.get(User, opened.user_id), 999)):
        with pytest.raises(OrderNotFoundError):
            create_master_action(
                db, user, order_id, CloseRequest(request_key="k"),
                redis=redis, get_quotes=lambda *_: {},
            )


@pytest.mark.asyncio
async def test_action_that_cannot_be_queued(db, redis, opened, act, parts, monkeypatch):
    def down(*_args, **_kwargs):
        raise RedisConnectionError("down")

    monkeypatch.setattr(redis, "pipeline", down)
    action = await act(opened)
    assert (parts(action)[0].status, action.status) == (Part.FAILED, Action.FAILED)
    assert parts(action)[0].reason == "could not be queued"


# --- lost answers ---


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [True, False])
@pytest.mark.parametrize("fraction", [HALF, D(1)])
async def test_lost_answer_on_a_close_never_closes_twice(
    db, redis, opened, account, broker, make_worker, act, parts, resolve, disconnect, fraction,
    monkeypatch,
):
    sent, real = [], broker.close_position

    async def counting(*args):
        sent.append(args)
        return await real(*args)

    monkeypatch.setattr(broker, "close_position", counting)
    broker.lose_next_order_reply(disconnect=disconnect)
    action = await act(opened, fraction=fraction)
    await work(make_worker, [account])
    [part] = parts(action)
    assert part.status is Part.UNKNOWN
    assert action.status is Action.DISPATCHING

    assert await resolve(part)
    assert parts(action)[0].status is Part.DONE
    assert len(sent) == 1
    assert redis.llen(queue_key(account.id)) == 0
    left = [p.volume for p in await broker.get_positions()]
    [child] = children(db, opened)
    if fraction == 1:
        assert (left, child.status) == ([], Child.CLOSED)
    else:
        assert (left, child.status, child.volume) == ([D("2.5")], Child.FILLED, D("2.5"))


@pytest.mark.asyncio
async def test_lost_answer_on_a_modify(
    db, opened, account, broker, make_worker, act, parts, resolve
):
    broker.lose_next_order_reply()
    action = await act(opened, sl=NEW_SL)
    await work(make_worker, [account])
    assert await resolve(parts(action)[0])
    assert (parts(action)[0].status, parts(action)[0].attempts) == (Part.DONE, 1)
    assert children(db, opened)[0].sl == NEW_SL


@pytest.fixture
def never_arrives(broker, monkeypatch):
    """Changes and closes get lost on the way to the broker, while `lost` isn't empty."""
    lost, close, modify = [True], broker.close_position, broker.modify_position

    def flaky(real):
        async def call(*args, **kwargs):
            if lost:
                raise ConnectionLost("gone")
            return await real(*args, **kwargs)

        return call

    monkeypatch.setattr(broker, "close_position", flaky(close))
    monkeypatch.setattr(broker, "modify_position", flaky(modify))
    return lost


@pytest.mark.asyncio
async def test_close_that_never_arrived_is_sent_again(
    db, opened, account, broker, never_arrives, make_worker, act, parts, resolve
):
    action = await act(opened, fraction=HALF)
    await work(make_worker, [account])
    assert not await resolve(parts(action)[0])  # too early: it could still be on its way
    assert parts(action)[0].status is Part.UNKNOWN
    never_arrives.clear()
    assert await resolve(parts(action)[0], settle_time=timedelta(0))
    assert parts(action)[0].status is Part.QUEUED
    await work(make_worker, [account])
    assert (parts(action)[0].status, parts(action)[0].attempts) == (Part.DONE, 2)
    assert (await broker.get_positions())[0].volume == D("2.5")
    assert "order.partial_close.requeued" in audit_actions(db)


@pytest.mark.asyncio
async def test_first_close_arrives_late(
    opened, account, broker, never_arrives, make_worker, act, parts, resolve
):
    """It shows up after we decided to try again. The second try sees that and sends nothing."""
    action = await act(opened, fraction=HALF)
    await work(make_worker, [account])
    assert await resolve(parts(action)[0], settle_time=timedelta(0))
    never_arrives.clear()
    [position] = await broker.get_positions()
    await broker.close_position(position.position_id, D("2.5"))
    await work(make_worker, [account])
    assert (parts(action)[0].status, parts(action)[0].attempts) == (Part.DONE, 1)
    assert (await broker.get_positions())[0].volume == D("2.5")


@pytest.mark.asyncio
async def test_gives_up_after_three_attempts(
    opened, account, never_arrives, make_worker, act, parts, resolve
):
    action = await act(opened)
    for _ in range(3):
        await work(make_worker, [account])
        assert await resolve(parts(action)[0])
    [part] = parts(action)
    assert (part.status, part.reason, part.attempts) == (Part.FAILED, "max_attempts", 3)


@pytest.mark.asyncio
async def test_only_old_changes_are_given_up_not_old_closes(
    db, opened, account, never_arrives, make_worker, act, parts, resolve
):
    change = await act(opened, sl=NEW_SL)
    await work(make_worker, [account])
    assert await resolve(parts(change)[0], max_age=timedelta(0))
    assert (parts(change)[0].status, parts(change)[0].reason) == (Part.FAILED, "stale")
    close = await act(opened)
    await work(make_worker, [account])
    assert await resolve(parts(close)[0], max_age=timedelta(0))
    assert parts(close)[0].status is Part.QUEUED


@pytest.mark.asyncio
async def test_unreachable_broker_stays_unknown(
    opened, account, broker, make_worker, act, parts, resolve, monkeypatch
):
    async def down():
        raise ConnectionLost("no network")

    action = await act(opened)
    broker.drop_connection()
    await work(make_worker, [account])
    with monkeypatch.context() as patch:
        patch.setattr(broker, "connect", down)
        for _ in range(4):
            assert not await resolve(parts(action)[0])
    assert (parts(action)[0].status, parts(action)[0].attempts) == (Part.UNKNOWN, 0)
    assert await resolve(parts(action)[0])  # back: nothing was sent yet, so do it now
    await work(make_worker, [account])
    assert parts(action)[0].status is Part.DONE


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_in", ["start_action", "save_action_done"])
async def test_crash_recovery(
    redis, opened, account, broker, make_worker, act, parts, resolve, monkeypatch, crash_in
):
    """Before anything was sent, and after the close was carried out."""
    action = await act(opened, fraction=HALF)

    def lost_too(*_args):
        raise RuntimeError("power cut")

    with monkeypatch.context() as patch:
        # The database step fails, and so does saving "unknown"
        patch.setattr(worker, crash_in, lost_too)
        patch.setattr(worker, "mark_action_unknown", lost_too)
        with pytest.raises(RuntimeError):
            await make_worker(account).run_once(0.05)
    assert redis.llen(processing_key(account.id)) == 1

    await make_worker(account).recover()
    assert parts(action)[0].status is Part.UNKNOWN
    assert await resolve(parts(action)[0])
    if parts(action)[0].status is Part.QUEUED:
        await work(make_worker, [account])
    assert parts(action)[0].status is Part.DONE
    assert (await broker.get_positions())[0].volume == D("2.5")


@pytest.mark.asyncio
async def test_recovery_leaves_waiting_actions_alone(opened, account, make_worker, act, parts):
    action = await act(opened)
    await make_worker(account).recover()
    assert parts(action)[0].status is Part.QUEUED


# --- order of events ---


@pytest.mark.asyncio
async def test_events_per_account_stay_in_order(
    db, redis, place, opened, account, broker, make_worker, act
):
    """Open, then modify, then close: also with a second trade in between."""
    await act(opened, sl=NEW_SL)
    second = await place()
    await act(opened, fraction=HALF)
    await act(opened)
    items = [parse_item(raw)[0] for raw in reversed(redis.lrange(queue_key(account.id), 0, -1))]
    assert items == [True, False, True, True]
    before = len(audit_actions(db))
    await work(make_worker, [account] * 4)
    done = [a for a in audit_actions(db)[before:] if a.endswith(("done", "filled"))]
    assert done == [
        "order.modify.done", "order.filled", "order.partial_close.done", "order.close.done",
    ]
    assert children(db, opened)[0].status is Child.CLOSED
    assert children(db, second)[0].status is Child.FILLED
    assert len(await broker.get_positions()) == 1


@pytest.mark.asyncio
async def test_close_waits_for_an_order_on_its_way(
    db, registry, place, make_worker, act, parts, resolve
):
    """Placed and closed at once, before any worker has done something."""
    accounts = add_accounts(db, "100000", "50000")
    registry.get(accounts[1]).reject_next_order("market closed")
    master = await place()
    action = await act(master, fraction=HALF)
    assert [p.status for p in parts(action)] == [Part.QUEUED] * 2
    await work(make_worker, accounts * 2)
    assert [(p.status, p.reason) for p in parts(action)] == [
        (Part.DONE, None), (Part.SKIPPED, "no open position: the order was rejected"),
    ]
    assert [p.volume for p in await registry.get(accounts[0]).get_positions()] == [D("2.5")]
    db.refresh(action)
    assert action.status is Action.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [False, True])
async def test_close_waits_for_an_unknown_order(
    db, redis, registry, async_redis, db_thread, place, make_worker, act, parts, resolve,
    monkeypatch, crash,
):
    """The order's answer was lost: is there a position or not? The close must not guess."""
    monkeypatch.setattr(worker, "TURN_PAUSE", 0)
    [account] = add_accounts(db, "100000")
    broker = registry.get(account)
    broker.lose_next_order_reply()
    master = await place()
    action = await act(master)
    await work(make_worker, [account] * 2)
    assert children(db, master)[0].status is Child.UNKNOWN
    assert parts(action)[0].status is Part.QUEUED  # back in line
    if crash:
        redis.flushall()
        await make_worker(account).recover()
        assert parts(action)[0].status is Part.UNKNOWN
        assert await resolve(parts(action)[0])
        assert parts(action)[0].status is Part.QUEUED  # not "already closed"
        await work(make_worker, [account])
        assert parts(action)[0].status is Part.QUEUED

    [child] = children(db, master)
    assert await resolve_unknown(
        child.id, child.client_order_id, account.id, broker, async_redis, db_thread
    )
    assert children(db, master)[0].status is Child.FILLED
    await work(make_worker, [account])
    assert parts(action)[0].status is Part.DONE
    assert children(db, master)[0].status is Child.CLOSED
    assert await broker.get_positions() == []


@pytest.mark.asyncio
async def test_order_filled_while_the_close_is_being_settled(
    db, opened, act, parts, db_thread
):
    """The broker was asked before the order was known to be filled. "No position" is then
    old news, and must not mark the open trade as closed."""
    action = await act(opened)
    part = parts(action)[0]
    await db_thread.run(mark_action_unknown, part.id, "test")
    await db_thread.run(
        settle_unknown_action, part.id, None, timedelta(seconds=30), timedelta(0)
    )
    assert parts(action)[0].status is Part.QUEUED
    assert children(db, opened)[0].status is Child.FILLED


@pytest.mark.asyncio
async def test_kill_switch_blocks_the_order_so_the_close_is_skipped(
    db, redis, place, make_worker, act, parts
):
    accounts = add_accounts(db, "100000")
    action = await act(await place())
    set_kill_switch(redis, True)
    await work(make_worker, accounts * 2)
    assert parts(action)[0].reason == "no open position: the order was blocked"


@pytest.mark.asyncio
async def test_disabled_account_keeps_a_worker_while_a_close_waits(db, factory, place, act):
    [account] = add_accounts(db, "100000")
    await act(await place())
    account.enabled = False
    db.commit()
    assert [a.id for a in find_accounts_to_serve(factory)] == [account.id]


@pytest.mark.asyncio
async def test_later_action_waits_for_an_unknown_one(
    redis, opened, account, broker, make_worker, act, parts, resolve, monkeypatch
):
    """An old SL must never overwrite a newer one."""
    monkeypatch.setattr(worker, "TURN_PAUSE", 0)
    broker.lose_next_order_reply()
    first = await act(opened, sl=NEW_SL)
    second = await act(opened, sl=D("1.08450"))
    await work(make_worker, [account])
    await broker.connect()
    assert await make_worker(account).handle_action(parts(second)[0].id) is Wait.WAIT
    await work(make_worker, [account])  # not its turn: goes back in line
    assert parts(second)[0].status is Part.QUEUED
    assert redis.lrange(queue_key(account.id), 0, -1) == [
        action_item(parts(second)[0].id).encode()
    ]
    assert await resolve(parts(first)[0])
    await work(make_worker, [account])
    assert [parts(a)[0].status for a in (first, second)] == [Part.DONE] * 2
    assert (await broker.get_positions())[0].sl == D("1.0845")


@pytest.mark.asyncio
async def test_same_action_many_times_at_once(
    redis, opened, account, broker, make_worker, act, parts
):
    action = await act(opened, fraction=HALF)
    redis.lpush(queue_key(account.id), *[action_item(parts(action)[0].id)] * 29)
    broker.set_latency(0.005)
    await asyncio.gather(*(make_worker(account).run_once(0.05) for _ in range(30)))
    assert parts(action)[0].attempts == 1
    assert (await broker.get_positions())[0].volume == D("2.5")


@pytest.mark.asyncio
async def test_stress_on_real_postgres(
    pg_engine, async_redis, redis, registry, monkeypatch
):
    """Several workers and resolvers, lost answers, and clicks at the same time as fills."""
    monkeypatch.setattr(resolve_unknown_action, "__kwdefaults__",
                        resolve_unknown_action.__kwdefaults__ | {"settle_time": timedelta(0)})
    monkeypatch.setattr(worker, "TURN_PAUSE", 0.01)
    monkeypatch.setattr("app.copier.recovery.retry_delay", lambda _failures: 0.01)
    make_session = sessionmaker(pg_engine, expire_on_commit=False)
    amount = 12
    with make_session() as session:
        user = User(email="me@example.com", password_hash="x")
        session.add(user)
        [account] = add_accounts(session, "100000")
        broker = registry.get(account)
        await broker.connect()
        for n in range(amount):
            master = MasterOrder(user_id=user.id, request_key=f"key-{n}", symbol="EURUSD",
                                 side=OrderSide.BUY, sl=SL)
            session.add(master)
            session.flush()
            answer = await broker.place_order(OrderRequest(
                client_order_id=f"c-{n}", symbol="EURUSD", side=master.side,
                volume=D(1), sl=SL,
            ))
            session.add(ChildOrder(
                master_id=master.id, account_id=account.id, client_order_id=f"c-{n}",
                volume=D(1), sl=SL, status=Child.FILLED, position_id=answer.position_id,
                fill_price=answer.fill_price,
            ))
        session.commit()
        user_id, account_id = user.id, account.id

    rng = random.Random(28)  # noqa: S311 - always the same bad luck
    real, tries = broker.close_position, {}

    async def unreliable(position_id, volume=None):
        tries[position_id] = tries.get(position_id, 0) + 1
        luck = rng.random()
        if tries[position_id] < 3 and luck < 0.3:
            raise ConnectionLost("never arrived")
        result = await real(position_id, volume)
        if luck < 0.6:
            raise TimeoutError("done, but the answer got lost")
        return result

    monkeypatch.setattr(broker, "close_position", unreliable)
    quotes = await fetch_quotes(registry, [account], "EURUSD")
    clicks = DbThread(make_session)
    threads = [DbThread(make_session) for _ in range(6)]
    stop = asyncio.Event()

    def click(factory, order_id, request):
        with factory() as session:
            create_master_action(
                session, session.get(User, user_id), order_id, request,
                redis=redis, get_quotes=lambda *_: quotes,
            )

    async def keep_working(thread):
        runner = AccountWorker(account_id, broker, async_redis, thread)
        while not stop.is_set():
            await runner.run_once(0.05)

    tasks = [asyncio.create_task(keep_working(thread)) for thread in threads[:3]]
    tasks += [
        asyncio.create_task(
            UnknownResolver(registry, async_redis, thread, poll_seconds=0.01).run(stop)
        )
        for thread in threads[3:]
    ]
    for order_id in range(1, amount + 1):
        await clicks.run(click, order_id, ModifyRequest(request_key=f"m{order_id}", sl=NEW_SL))
        await clicks.run(
            click, order_id, CloseRequest(request_key=f"c{order_id}", fraction=D("0.3"))
        )

    def finished():
        with make_session() as session:
            return set(session.scalars(select(ChildAction.status))) <= {Part.DONE, Part.FAILED}

    try:
        async with asyncio.timeout(60):  # usually 4 seconds, more on a busy computer
            while not finished():
                await asyncio.sleep(0.05)
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        for thread in (*threads, clicks):
            thread.close()

    positions = {p.position_id: p for p in await broker.get_positions()}
    assert len(positions) == amount
    with make_session() as session:
        for child in session.scalars(select(ChildOrder)):
            position = positions[child.position_id]
            assert (position.volume, position.sl) == (D("0.7"), NEW_SL)  # 0.3 closed only once
            assert (child.volume, child.sl) == (D("0.7"), NEW_SL)
        assert set(session.scalars(select(ChildAction.status))) == {Part.DONE}
        assert set(session.scalars(select(MasterAction.status))) == {Action.COMPLETED}
    assert max(tries.values()) > 1


# --- status rules ---


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ([(Part.DONE, None), (Part.SKIPPED, "blocked")], Action.COMPLETED),
        ([(Part.DONE, None), (Part.UNKNOWN, None)], Action.DISPATCHING),
        ([(Part.DONE, None), (Part.FAILED, "x")], Action.PARTIALLY_FAILED),
        ([(Part.DONE, None), (Part.SKIPPED, NOT_FILLED_YET)], Action.PARTIALLY_FAILED),
        ([(Part.SKIPPED, "x"), (Part.FAILED, "x")], Action.FAILED),
        ([(Part.SKIPPED, "x")], Action.FAILED),
        ([], Action.FAILED),
    ],
)
def test_action_status(found, expected):
    assert action_status_from(found) is expected


def test_action_transitions():
    assert set(ACTION_TRANSITIONS) == set(Part)
    for final in (Part.DONE, Part.SKIPPED, Part.FAILED):
        assert ACTION_TRANSITIONS[final] == set()
    with pytest.raises(IllegalTransitionError):  # never straight back to sending
        change_action_status(ChildAction(status=Part.UNKNOWN), Part.SENT)


# --- API ---

ORDER = {"request_key": "request-0001", "symbol": "EURUSD", "side": "buy", "sl": "1.08310"}


@pytest.fixture
def api(logged_in, registry, db):
    """Logged in, with one filled trade on two accounts and one blocked copy."""
    app.dependency_overrides[_registry] = lambda: registry
    add_accounts(db, "100000", "50000")
    add_accounts(db, "100000", enabled=False)
    assert logged_in.post("/orders", json=ORDER).status_code == 201
    for child in db.scalars(select(ChildOrder).where(ChildOrder.status == Child.QUEUED)):
        child.status, child.position_id, child.fill_price = Child.FILLED, "1", D("1.0851")
    db.commit()
    return logged_in


def test_api_modify_and_close(api, db):
    body = {"request_key": "modify-0001", "sl": "1.0840"}
    first = api.post("/orders/1/modify", json=body)
    assert first.status_code == 201
    action = first.json()
    assert (action["kind"], action["params"]) == ("modify_sl_tp", {"sl": "1.084"})
    assert [c["status"] for c in action["children"]] == ["queued", "queued", "skipped"]
    assert action["children"][2]["reason"] == "no open position: the order was blocked"
    again = api.post("/orders/1/modify", json=body)
    assert (again.status_code, again.json()["id"]) == (200, action["id"])

    close = api.post("/orders/1/close", json={"request_key": "close-00001"})
    assert (close.status_code, close.json()["kind"]) == (201, "close")
    half = api.post("/orders/1/close", json={"request_key": "close-00002", "fraction": "0.5"})
    assert (half.json()["kind"], half.json()["params"]) == ("partial_close", {"fraction": "0.5"})
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "order.partial_close")).one()
    assert (entry.actor, entry.ip, entry.target) == ("user:1", "203.0.113.7", "master_order:1")
    assert api.get("/orders/1").json()["children"][0]["sl"].startswith("1.0831")


def test_api_tp_left_out_or_null(api, db):
    for n, (extra, params) in enumerate(
        [({}, {"sl": "1.084"}), ({"tp": None}, {"sl": "1.084", "tp": None}),
         ({"tp": "1.09"}, {"sl": "1.084", "tp": "1.09"})]
    ):
        body = {"request_key": f"modify-000{n}", "sl": "1.084"} | extra
        assert api.post("/orders/1/modify", json=body).json()["params"] == params


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("modify", {}),
        ("modify", {"tp": "1.09"}),
        ("modify", {"sl": None}),
        ("modify", {"sl": "0"}),
        ("modify", {"sl": 1.084}),
        ("modify", {"sl": "1.084", "fraction": "1"}),
        ("close", {"fraction": "0"}),
        ("close", {"fraction": "-0.5"}),
        ("close", {"fraction": "1.01"}),
        ("close", {"fraction": "NaN"}),
        ("close", {"request_key": "short"}),
    ],
)
def test_api_refuses_bad_requests(api, db, path, body):
    response = api.post(f"/orders/1/{path}", json={"request_key": "request-0002"} | body)
    assert response.status_code == 422
    assert db.scalar(select(func.count()).select_from(MasterAction)) == 0


def test_api_errors(api, client):
    body = {"request_key": "request-0002"}
    assert api.post("/orders/99/close", json=body).status_code == 404
    assert api.post("/orders/1/close", json=body).status_code == 201
    assert api.post("/orders/1/modify", json=body | {"sl": "1.084"}).status_code == 409
    del client.headers["X-Requested-With"]
    assert client.post("/orders/1/close", json=body).status_code == 403


@pytest.mark.parametrize("path", ["modify", "close"])
def test_api_needs_a_session(client, path):
    body = {"request_key": "request-0002", "sl": "1.084"}
    assert client.post(f"/orders/1/{path}", json=body).status_code == 401
