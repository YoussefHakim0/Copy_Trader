"""The status of a master order follows from the status of its copies."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ChildOrder, ChildOrderStatus, MasterOrder, MasterOrderStatus

_S = ChildOrderStatus
BUSY = {_S.PENDING, _S.QUEUED, _S.SENT, _S.UNKNOWN}
TRADED = {_S.FILLED, _S.CLOSED}

# Every allowed step in the life of a child order. Everything else is a bug.
TRANSITIONS: dict[ChildOrderStatus, set[ChildOrderStatus]] = {
    _S.PENDING: {_S.BLOCKED, _S.QUEUED},
    _S.QUEUED: {_S.SENT, _S.BLOCKED, _S.FAILED, _S.UNKNOWN},  # unknown: found after a crash
    _S.SENT: {_S.FILLED, _S.REJECTED, _S.UNKNOWN},
    # queued: only after the broker said it never got the order
    _S.UNKNOWN: {_S.FILLED, _S.REJECTED, _S.QUEUED, _S.FAILED},
    _S.FILLED: {_S.CLOSED},
    _S.BLOCKED: set(),
    _S.REJECTED: set(),
    _S.FAILED: set(),
    _S.CLOSED: set(),
}


class IllegalTransitionError(Exception):
    pass


def change_status(child: ChildOrder, new: ChildOrderStatus) -> None:
    if new not in TRANSITIONS[child.status]:
        raise IllegalTransitionError(f"order {child.id}: {child.status} -> {new} is not allowed")
    child.status = new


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
