"""The status of a master order follows from the status of its copies."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ChildOrder, ChildOrderStatus, MasterOrder, MasterOrderStatus

BUSY = {ChildOrderStatus.PENDING, ChildOrderStatus.QUEUED, ChildOrderStatus.SENT}
TRADED = {ChildOrderStatus.FILLED, ChildOrderStatus.CLOSED}


def master_status_from(children: Iterable[ChildOrderStatus]) -> MasterOrderStatus:
    """Blocked copies are not failures: our own rules left them out on purpose.

    But if no account got the trade at all, the master order failed.
    """
    statuses = set(children) - {ChildOrderStatus.BLOCKED}
    if statuses & BUSY:
        return MasterOrderStatus.DISPATCHING
    if not statuses & TRADED:
        return MasterOrderStatus.FAILED
    return (
        MasterOrderStatus.COMPLETED if statuses <= TRADED else MasterOrderStatus.PARTIALLY_FAILED
    )


def update_master_status(session: Session, master_id: int) -> None:
    """The caller commits. Locks the master first, so that when two workers finish at the
    same moment, the second one sees the result of the first."""
    session.flush()
    master = session.scalars(
        select(MasterOrder).where(MasterOrder.id == master_id).with_for_update()
    ).one()
    statuses = session.scalars(select(ChildOrder.status).where(ChildOrder.master_id == master_id))
    master.status = master_status_from(statuses)
