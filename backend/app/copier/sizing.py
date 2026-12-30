"""How many lots should each account trade? Pure maths: no database, broker or network.

The volume of an order is always rounded DOWN, so the real risk is never above the requested
risk. Only the volume of a close is rounded UP, so never less is closed than asked.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, localcontext
from fractions import Fraction

from app.connectors.base import Side, SymbolSpec, require_decimal
from app.models import SizingMode

ZERO = Decimal(0)


@dataclass(frozen=True, kw_only=True)
class SizingResult:
    volume: Decimal  # in lots; 0 if skipped
    risk_amount: Decimal  # money lost if the SL is hit, in account currency (not rounded)
    skipped: bool = False  # True: do not trade on this account
    reason: str = ""  # why it was skipped or capped; empty if nothing special happened


@dataclass(frozen=True, kw_only=True)
class MasterOrder:
    """The trade typed in the dashboard, before it is copied."""

    spec: SymbolSpec
    side: Side
    entry_price: Decimal
    sl_price: Decimal
    volume: Decimal | None = None  # only needed for accounts in MULTIPLIER mode


@dataclass(frozen=True, kw_only=True)
class SizingAccount:
    label: str
    balance: Decimal
    mode: SizingMode
    value: Decimal
    max_lot: Decimal | None = None


def _skip(reason: str) -> SizingResult:
    return SizingResult(volume=ZERO, risk_amount=ZERO, skipped=True, reason=reason)


def _round_down(volume: Fraction | Decimal, step: Decimal) -> Decimal:
    steps = Fraction(volume) // Fraction(step)  # whole steps only, the rest is dropped
    return steps * step


def _to_decimal(value: Fraction) -> Decimal:
    with localcontext(rounding=ROUND_DOWN):
        return Decimal(value.numerator) / Decimal(value.denominator)


def size_order(
    mode: SizingMode,
    value: Decimal,
    account_balance: Decimal,
    spec: SymbolSpec,
    entry_price: Decimal,
    sl_price: Decimal,
    master_volume: Decimal | None = None,
    max_lot: Decimal | None = None,
) -> SizingResult:
    """Calculate the volume for one account.

    value means: the risk in % of the balance (RISK_PERCENT), the factor for the master
    volume (MULTIPLIER), or the lots themselves (FIXED).

    Impossible input raises TypeError or ValueError. An account that can't take the trade
    is returned with skipped=True.
    """
    mode = SizingMode(mode)
    require_decimal("value", value, positive=True)
    require_decimal("account_balance", account_balance)
    require_decimal("entry_price", entry_price, positive=True)
    require_decimal("sl_price", sl_price, positive=True)
    if master_volume is not None:
        require_decimal("master_volume", master_volume, positive=True)
    if max_lot is not None:
        require_decimal("max_lot", max_lot, positive=True)
    if entry_price == sl_price:
        raise ValueError("the stop loss must not be at the entry price (distance is zero)")
    if mode is SizingMode.RISK_PERCENT and value > 100:
        raise ValueError("can't risk more than 100% of the balance")
    if mode is SizingMode.MULTIPLIER and master_volume is None:
        raise ValueError("master_volume is required in multiplier mode")

    if account_balance <= 0:
        return _skip("no balance")

    # Fractions are exact. Decimal rounds after 28 digits, which could push a result up
    # to the next volume step, and so above the requested risk.
    distance = abs(Fraction(entry_price) - Fraction(sl_price))
    # Assumes tick_value is already in the account currency. Currency conversion will be
    # handled with the real connector later.
    loss_per_lot = distance / Fraction(spec.tick_size) * Fraction(spec.tick_value)

    if mode is SizingMode.RISK_PERCENT:
        risk_money = Fraction(account_balance) * Fraction(value) / 100
        wanted = risk_money / loss_per_lot
    elif mode is SizingMode.MULTIPLIER:
        wanted = Fraction(master_volume) * Fraction(value)
    else:
        wanted = Fraction(value)

    volume = _round_down(wanted, spec.volume_step)
    reason = ""

    limit, limit_name = spec.volume_max, "the symbol's maximum volume"
    if max_lot is not None and max_lot < limit:
        limit, limit_name = max_lot, "the account's max lot"
    if volume > limit:
        volume = _round_down(limit, spec.volume_step)
        reason = f"capped at {limit_name} of {limit}"

    if volume < spec.volume_min:
        text = f"below minimum volume of {spec.volume_min}"
        return _skip(f"{text} ({reason})" if reason else text)

    risk = _to_decimal(Fraction(volume) * loss_per_lot)
    return SizingResult(volume=volume, risk_amount=risk, reason=reason)


def close_volume(volume: Decimal, fraction: Decimal, spec: SymbolSpec) -> tuple[Decimal, str]:
    """How many of the open lots to close, and a reason if it is more than asked for."""
    require_decimal("volume", volume, positive=True)
    require_decimal("fraction", fraction, positive=True)
    if fraction > 1:
        raise ValueError("fraction must not be more than 1")
    if fraction == 1:
        return volume, ""
    steps = -(-(Fraction(volume) * Fraction(fraction)) // Fraction(spec.volume_step))  # up
    # A broker doesn't accept less than its minimum, also not for a close
    closing = max(steps * spec.volume_step, spec.volume_min)
    if closing >= volume:
        return volume, "closed everything: the position can't be split into smaller parts"
    rest = volume - closing
    if rest < spec.volume_min:
        return volume, (
            f"closed everything: the remaining {rest} lots would be below the minimum"
            f" of {spec.volume_min}"
        )
    return closing, ""


def check_stop_loss_side(side: Side, entry_price: Decimal, sl_price: Decimal) -> None:
    require_decimal("entry_price", entry_price, positive=True)
    require_decimal("sl_price", sl_price, positive=True)
    if side is Side.BUY and sl_price > entry_price:
        raise ValueError("the stop loss of a buy must be below the entry price")
    if side is Side.SELL and sl_price < entry_price:
        raise ValueError("the stop loss of a sell must be above the entry price")


def preview_sizes(
    order: MasterOrder, accounts: Iterable[SizingAccount]
) -> list[tuple[SizingAccount, SizingResult]]:
    """Size one master order for every account, in the same order, for the lot preview.

    Uses the same symbol spec for every account.
    """
    check_stop_loss_side(order.side, order.entry_price, order.sl_price)
    return [
        (
            account,
            size_order(
                account.mode,
                account.value,
                account.balance,
                order.spec,
                order.entry_price,
                order.sl_price,
                master_volume=order.volume,
                max_lot=account.max_lot,
            ),
        )
        for account in accounts
    ]
