from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.connectors.base import Side
from app.models import (
    Account,
    Base,
    ChildOrder,
    ChildOrderStatus,
    MasterOrder,
    MasterOrderStatus,
    OrderSide,
    OrderType,
    Platform,
    Program,
    SizingMode,
    User,
)

# SQLite stores decimals as floats; fine for these structure tests, real DB is Postgres
pytestmark = pytest.mark.filterwarnings("ignore:Dialect sqlite:sqlalchemy.exc.SAWarning")

D = Decimal


@pytest.fixture
def session():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(User(email="me@example.com", password_hash="x"))
        s.add_all(
            Account(
                label=f"HS {n}",
                platform=Platform.MT5,
                program=Program.HIGH_STAKES,
                size_usd=D("100000"),
                broker_login=str(n),
                broker_server="demo",
                sizing_value=D("1"),
                daily_loss_limit_pct=D("5"),
                max_loss_limit_pct=D("10"),
            )
            for n in (1, 2)
        )
        s.commit()
        yield s
    engine.dispose()


def make_master(**overrides) -> MasterOrder:
    values = {
        "user_id": 1,
        "request_key": "click-1",
        "symbol": "EURUSD",
        "side": OrderSide.BUY,
        "sl": D("1.08"),
    }
    return MasterOrder(**(values | overrides))


def make_child(**overrides) -> ChildOrder:
    return ChildOrder(**({"account_id": 1, "client_order_id": "c-1", "sl": D("1.08")} | overrides))


def assert_refused(session, *objects):
    session.add_all(objects)
    with pytest.raises((IntegrityError, StatementError)):
        session.commit()
    session.rollback()


# --- master orders ---


def test_new_master_order_has_safe_defaults(session):
    master = make_master()
    session.add(master)
    session.commit()
    assert (master.status, master.order_type) == (MasterOrderStatus.PENDING, OrderType.MARKET)
    assert (master.sizing_mode, master.sizing_value) == (None, None)  # accounts decide
    assert master.created_at is not None


def test_double_click_cannot_create_two_orders(session):
    session.add(make_master())
    session.commit()
    assert_refused(session, make_master())
    assert session.scalar(select(func.count()).select_from(MasterOrder)) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"sl": None},
        {"sl": D("0")},
        {"sl": D("-1")},
        {"tp": D("0")},
        {"tp": D("1.07")},  # a buy with the TP below the SL
        {"side": OrderSide.SELL, "tp": D("1.09")},  # a sell with the TP above the SL
        {"volume": D("0")},
        {"side": "hold"},
        {"order_type": "limit"},
        {"status": "unknown"},
        {"user_id": 99},
        {"sizing_mode": SizingMode.FIXED},  # mode without value
        {"sizing_value": D("1")},  # value without mode
        {"sizing_mode": SizingMode.FIXED, "sizing_value": D("0")},
    ],
)
def test_bad_master_orders_are_refused(session, bad):
    assert_refused(session, make_master(**bad))


def test_good_tp_and_own_sizing_are_accepted(session):
    session.add_all(
        [
            make_master(tp=D("1.09")),
            make_master(request_key="click-2", side=OrderSide.SELL, tp=D("1.07")),
            make_master(
                request_key="click-3",
                sizing_mode=SizingMode.MULTIPLIER,
                sizing_value=D("0.5"),
                volume=D("2"),
            ),
        ]
    )
    session.commit()


# --- child orders ---


@pytest.fixture
def master(session):
    master = make_master()
    session.add(master)
    session.commit()
    return master


def test_one_copy_per_account(session, master):
    master.children = [make_child(), make_child(account_id=2, client_order_id="c-2")]
    session.commit()
    assert [c.status for c in master.children] == [ChildOrderStatus.PENDING] * 2
    assert_refused(session, make_child(master_id=master.id, client_order_id="c-3"))


def test_client_order_id_is_unique(session, master):
    master.children = [make_child()]
    session.commit()
    assert_refused(session, make_child(master_id=master.id, account_id=2))


@pytest.mark.parametrize(
    "bad",
    [
        {"account_id": 99},
        {"client_order_id": None},
        {"volume": D("0")},
        {"risk_amount": D("-1")},
        {"sizing_mode": SizingMode.FIXED},
        {"status": "unknown"},
        {"status": ChildOrderStatus.BLOCKED},  # no reason
        {"status": ChildOrderStatus.REJECTED},
        {"status": ChildOrderStatus.FAILED},
        {"status": ChildOrderStatus.QUEUED},  # no volume
        {"status": ChildOrderStatus.SENT},
        {"status": ChildOrderStatus.FILLED, "volume": D("1")},  # no position or price
        {"status": ChildOrderStatus.CLOSED, "volume": D("1"), "position_id": "7"},
    ],
)
def test_bad_child_orders_are_refused(session, master, bad):
    assert_refused(session, make_child(**({"master_id": master.id} | bad)))


def test_normal_life_of_a_child_order(session, master):
    child = make_child(
        master_id=master.id,
        sizing_mode=SizingMode.RISK_PERCENT,
        sizing_value=D("1"),
        volume=D("5"),
        risk_amount=D("1000"),
    )
    session.add(child)
    session.commit()
    for status in (ChildOrderStatus.QUEUED, ChildOrderStatus.SENT):
        child.status = status
        session.commit()
    child.status, child.position_id, child.fill_price = ChildOrderStatus.FILLED, "7", D("1.0851")
    session.commit()
    child.status = ChildOrderStatus.CLOSED
    session.commit()


def test_blocked_order_needs_no_volume(session, master):
    session.add(
        make_child(
            master_id=master.id,
            status=ChildOrderStatus.BLOCKED,
            reason="below minimum volume of 0.01",
        )
    )
    session.commit()


# --- the history stays complete ---


@pytest.mark.parametrize("model", [User, Account, MasterOrder])
def test_nothing_with_orders_can_be_deleted(session, master, model):
    master.children = [make_child()]
    session.commit()
    session.delete(session.get(model, 1))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    assert session.scalar(select(func.count()).select_from(ChildOrder)) == 1


def test_connectors_use_the_same_buy_and_sell():
    assert Side is OrderSide
