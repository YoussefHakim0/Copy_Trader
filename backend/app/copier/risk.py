"""The rules that decide whether an order may be sent. They block, they never only warn.

To add a rule: write a function like the ones below and add it to DEFAULT_CHECKS.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from redis import Redis

from app.connectors.base import Price
from app.models import Account, ChildOrder, MasterOrder, OrderSide
from app.models.base import as_utc

logger = logging.getLogger(__name__)

KILL_SWITCH_KEY = "kill_switch"
DEFAULT_MAX_AGE = timedelta(seconds=30)  # the real value is ORDER_MAX_AGE_SECONDS


# --- kill switch: one setting for all accounts, off by default ---


def kill_switch_from(value: bytes | str | None) -> bool:
    """Missing means off. Anything else that isn't clearly "0" counts as on, to be safe."""
    return value is not None and value not in (b"0", "0")


def is_kill_switch_on(redis: Redis) -> bool:
    return kill_switch_from(redis.get(KILL_SWITCH_KEY))


def set_kill_switch(redis: Redis, on: bool) -> None:
    """A route that switches it OFF must use require_recent_2fa."""
    redis.set(KILL_SWITCH_KEY, "1" if on else "0")


# --- the rules ---


@dataclass(frozen=True, kw_only=True)
class RiskContext:
    """Everything the rules need besides the order and the account."""

    master: MasterOrder
    kill_switch: bool
    now: datetime
    max_age: timedelta = DEFAULT_MAX_AGE
    sizing_problem: str | None = None  # why sizing skipped this account


@dataclass(frozen=True)
class RiskDecision:
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None


# Returns the reason to block, or None if this rule has no objection
RiskCheck = Callable[[ChildOrder, Account, "RiskContext | ModifyContext"], str | None]


def kill_switch_is_off(_child: ChildOrder, _account: Account, ctx: RiskContext) -> str | None:
    return "kill switch is on" if ctx.kill_switch else None


def account_is_enabled(_child: ChildOrder, account: Account, _ctx: RiskContext) -> str | None:
    return None if account.enabled else "account is not enabled"


def order_has_stop_loss(_child: ChildOrder, _account: Account, ctx: RiskContext) -> str | None:
    return None if ctx.master.sl is not None and ctx.master.sl > 0 else "order has no stop loss"


def order_has_a_size(child: ChildOrder, _account: Account, ctx: RiskContext) -> str | None:
    if ctx.sizing_problem:
        return ctx.sizing_problem
    return None if child.volume is not None and child.volume > 0 else "order has no volume"


def order_is_fresh(child: ChildOrder, _account: Account, ctx: RiskContext) -> str | None:
    """The market has moved on: an order that waited too long must not be sent any more."""
    if ctx.now - as_utc(child.created_at) > ctx.max_age:
        return f"expired: waited more than {int(ctx.max_age.total_seconds())} seconds"
    return None


DEFAULT_CHECKS: tuple[RiskCheck, ...] = (
    kill_switch_is_off,
    account_is_enabled,
    order_has_stop_loss,
    order_has_a_size,
    order_is_fresh,
)


# --- the rules for changing the SL and TP of an open trade ---
# No kill switch and no "account is enabled" here: they stop new trades, but an open trade
# must always stay protected.


@dataclass(frozen=True, kw_only=True)
class ModifyContext:
    side: OrderSide
    sl: Decimal | None
    tp: Decimal | None
    price: Price
    requested_at: datetime
    now: datetime
    max_age: timedelta = DEFAULT_MAX_AGE

    @property
    def exit_price(self) -> Decimal:
        """A buy is closed at the bid, a sell at the ask."""
        return self.price.bid if self.side is OrderSide.BUY else self.price.ask


def stop_loss_stays(_child: ChildOrder, _account: Account, ctx: ModifyContext) -> str | None:
    return None if ctx.sl is not None and ctx.sl > 0 else "a stop loss can't be removed"


def new_levels_are_on_the_right_side(
    _child: ChildOrder, _account: Account, ctx: ModifyContext
) -> str | None:
    price, buy = ctx.exit_price, ctx.side is OrderSide.BUY
    if ctx.sl >= price if buy else ctx.sl <= price:
        return f"the stop loss of a {ctx.side} must be {_side(buy)} the price of {price}"
    if ctx.tp is not None and (ctx.tp <= price if buy else ctx.tp >= price):
        return f"the take profit of a {ctx.side} must be {_side(not buy)} the price of {price}"
    return None


def _side(below: bool) -> str:
    return "below" if below else "above"


def change_is_fresh(_child: ChildOrder, _account: Account, ctx: ModifyContext) -> str | None:
    if ctx.now - ctx.requested_at > ctx.max_age:
        return f"expired: waited more than {int(ctx.max_age.total_seconds())} seconds"
    return None


MODIFY_CHECKS: tuple[RiskCheck, ...] = (
    stop_loss_stays,
    new_levels_are_on_the_right_side,
    change_is_fresh,
)


class RiskEngine:
    def __init__(self, checks: Sequence[RiskCheck] = DEFAULT_CHECKS) -> None:
        self._checks = tuple(checks)

    def check(
        self, child: ChildOrder, account: Account, ctx: RiskContext | ModifyContext
    ) -> RiskDecision:
        """Stops at the first rule that objects. A rule that crashes blocks the order too."""
        for rule in self._checks:
            try:
                reason = rule(child, account, ctx)
            except Exception:
                logger.exception("Risk rule %s crashed", rule.__name__)
                reason = f"risk rule {rule.__name__} could not be checked"
            if reason:
                return RiskDecision(reason)
        return RiskDecision()
