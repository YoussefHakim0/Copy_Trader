"""Helpers shared by the copier tests."""

import asyncio
from decimal import Decimal

from sqlalchemy import func, select

from app.models import Account, AuditLog, ChildOrder, Platform, Program

D = Decimal
SL = D("1.08310")  # 20 pips below the simulated EURUSD ask price of 1.08510


def add_accounts(db, *sizes, **overrides):
    start = db.scalar(select(func.count()).select_from(Account))
    accounts = []
    for n, size in enumerate(sizes, start + 1):
        values = {
            "label": f"HS {n}",
            "platform": Platform.MT5,
            "program": Program.HIGH_STAKES,
            "size_usd": D(size),
            "broker_login": str(n),
            "broker_server": "simulated",
            "sizing_value": D("1"),
            "daily_loss_limit_pct": D("5"),
            "max_loss_limit_pct": D("10"),
            "enabled": True,
        }
        accounts.append(Account(**(values | overrides)))
    db.add_all(accounts)
    db.commit()
    return accounts


async def work(make_worker, accounts):
    """Let the worker of each account handle one order."""
    for account in accounts:
        assert await make_worker(account).run_once(0.05)


def children(db, master):
    db.expire_all()
    return db.scalars(
        select(ChildOrder).where(ChildOrder.master_id == master.id).order_by(ChildOrder.id)
    ).all()


def actions(db):
    db.expire_all()
    return [e.action for e in db.scalars(select(AuditLog).order_by(AuditLog.id))]


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)
