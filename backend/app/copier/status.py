"""The status of a master order follows from the status of its copies. The same goes for
actions on open trades."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    ChildAction,
    ChildActionStatus,
    ChildOrder,
    ChildOrderStatus,
    MasterAction,
    MasterActionStatus,
    MasterOrder,
    MasterOrderStatus,
)

_S = ChildOrderStatus
OPEN_SOON = {_S.PENDING, _S.QUEUED, _S.SENT, _S.UNKNOWN}  # could still become a position
BUSY = OPEN_SOON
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
        select(MasterOrder).where(MasterOrder.id == master_id).with_for_update(key_share=True)
    ).one()
    statuses = session.scalars(select(ChildOrder.status).where(ChildOrder.master_id == master_id))
    master.status = master_status_from(statuses)


# --- actions on open trades ---

NOT_FILLED_YET = "the order is not filled yet: try again when it is"

_A = ChildActionStatus
BUSY_ACTIONS = {_A.PENDING, _A.QUEUED, _A.SENT, _A.UNKNOWN}
ACTION_TRANSITIONS: dict[ChildActionStatus, set[ChildActionStatus]] = {
    _A.PENDING: {_A.QUEUED, _A.SKIPPED, _A.FAILED},
    # done: a second try finds out that the first one did arrive
    _A.QUEUED: {_A.SENT, _A.DONE, _A.SKIPPED, _A.FAILED, _A.UNKNOWN},
    _A.SENT: {_A.DONE, _A.SKIPPED, _A.FAILED, _A.UNKNOWN},
    # queued: only after looking at the real position
    _A.UNKNOWN: {_A.DONE, _A.SKIPPED, _A.FAILED, _A.QUEUED},
    _A.DONE: set(),
    _A.SKIPPED: set(),
    _A.FAILED: set(),
}


def change_action_status(part: ChildAction, new: ChildActionStatus) -> None:
    if new not in ACTION_TRANSITIONS[part.status]:
        raise IllegalTransitionError(f"action {part.id}: {part.status} -> {new} is not allowed")
    part.status = new


def action_status_from(
    parts: Iterable[tuple[ChildActionStatus, str | None]],
) -> MasterActionStatus:
    """From the (status, reason) of each part. Skipped is fine, unless a position may still
    open on that account: then the action missed it, and you must notice."""
    parts = list(parts)
    statuses = {status for status, _reason in parts}
    if statuses & BUSY_ACTIONS:
        return MasterActionStatus.DISPATCHING
    if _A.DONE not in statuses:
        return MasterActionStatus.FAILED
    missed = _A.FAILED in statuses or (_A.SKIPPED, NOT_FILLED_YET) in parts
    return MasterActionStatus.PARTIALLY_FAILED if missed else MasterActionStatus.COMPLETED


def update_action_status(session: Session, action_id: int) -> None:
    """Like update_master_status: locks the master action first. The caller commits."""
    session.flush()
    action = session.scalars(
        select(MasterAction).where(MasterAction.id == action_id).with_for_update(key_share=True)
    ).one()
    rows = session.execute(
        select(ChildAction.status, ChildAction.reason).where(ChildAction.action_id == action_id)
    )
    action.status = action_status_from((status, reason) for status, reason in rows)
