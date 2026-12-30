"""Orders: one MasterOrder is the trade you place, each ChildOrder is its copy on one account."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.account import Account
from app.models.base import Base, TimestampMixin, str_enum
from app.models.enums import (
    ChildOrderStatus,
    MasterOrderStatus,
    OrderSide,
    OrderType,
    SizingMode,
)

PRICE = Numeric(18, 8)
VOLUME = Numeric(14, 4)  # lots
SIZING_VALUE = Numeric(10, 4)  # same as accounts.sizing_value
MONEY = Numeric(14, 2)


class MasterOrder(TimestampMixin, Base):
    __tablename__ = "master_orders"
    __table_args__ = (
        CheckConstraint("sl > 0", name="sl_positive"),
        CheckConstraint("tp > 0", name="tp_positive"),
        CheckConstraint(
            "tp IS NULL OR (side = 'buy' AND tp > sl) OR (side = 'sell' AND tp < sl)",
            name="sl_tp_opposite_sides",
        ),
        CheckConstraint("volume > 0", name="volume_positive"),
        CheckConstraint("sizing_value > 0", name="sizing_value_positive"),
        CheckConstraint(
            "(sizing_mode IS NULL) = (sizing_value IS NULL)", name="sizing_mode_and_value_together"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    # Made up by the dashboard for each new order, so a double-click can't create two
    request_key: Mapped[str] = mapped_column(String(64), unique=True)

    symbol: Mapped[str] = mapped_column(String(32))
    side: Mapped[OrderSide] = mapped_column(str_enum(OrderSide, "side"))
    order_type: Mapped[OrderType] = mapped_column(
        str_enum(OrderType, "order_type"),
        default=OrderType.MARKET,
        server_default=OrderType.MARKET.value,
    )
    sl: Mapped[Decimal] = mapped_column(PRICE)  # required: no order without a stop loss
    tp: Mapped[Decimal | None] = mapped_column(PRICE)
    volume: Mapped[Decimal | None] = mapped_column(VOLUME)  # only needed for MULTIPLIER

    # Normally empty: each account uses its own setting. If set, it replaces the setting of
    # every account, for this trade only.
    sizing_mode: Mapped[SizingMode | None] = mapped_column(str_enum(SizingMode, "sizing_mode"))
    sizing_value: Mapped[Decimal | None] = mapped_column(SIZING_VALUE)

    status: Mapped[MasterOrderStatus] = mapped_column(
        str_enum(MasterOrderStatus, "status"),
        default=MasterOrderStatus.PENDING,
        server_default=MasterOrderStatus.PENDING.value,
    )

    # passive_deletes="all": leave it to the database, which refuses to delete a master
    # order that has copies
    children: Mapped[list[ChildOrder]] = relationship(
        back_populates="master", passive_deletes="all", order_by="ChildOrder.id"
    )

    def __repr__(self) -> str:
        return f"MasterOrder(id={self.id}, {self.side} {self.symbol}, status={self.status})"


class ChildOrder(TimestampMixin, Base):
    __tablename__ = "child_orders"
    __table_args__ = (
        UniqueConstraint("master_id", "account_id"),  # one copy per account
        CheckConstraint("volume > 0", name="volume_positive"),
        CheckConstraint("sl > 0", name="sl_positive"),
        CheckConstraint("tp > 0", name="tp_positive"),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint("risk_amount >= 0", name="risk_amount_not_negative"),
        CheckConstraint("fill_price > 0", name="fill_price_positive"),
        CheckConstraint("sizing_value > 0", name="sizing_value_positive"),
        CheckConstraint(
            "(sizing_mode IS NULL) = (sizing_value IS NULL)", name="sizing_mode_and_value_together"
        ),
        CheckConstraint(
            "status NOT IN ('blocked', 'rejected', 'failed') OR reason IS NOT NULL",
            name="reason_required",
        ),
        CheckConstraint(
            "status NOT IN ('queued', 'sent', 'unknown', 'filled', 'closed') OR volume IS NOT NULL",
            name="volume_required",
        ),
        CheckConstraint(
            "status NOT IN ('filled', 'closed')"
            " OR (position_id IS NOT NULL AND fill_price IS NOT NULL)",
            name="fill_details_required",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    master_id: Mapped[int] = mapped_column(ForeignKey("master_orders.id", ondelete="RESTRICT"))
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    # Sent to the broker. Sending the same id again never opens a second position
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True)

    # The result of the sizing module, and the setting that was really used
    sizing_mode: Mapped[SizingMode | None] = mapped_column(str_enum(SizingMode, "sizing_mode"))
    sizing_value: Mapped[Decimal | None] = mapped_column(SIZING_VALUE)
    # What is open now: gets smaller with a partial close. Stays as it was after a full close
    volume: Mapped[Decimal | None] = mapped_column(VOLUME)
    risk_amount: Mapped[Decimal | None] = mapped_column(MONEY)

    # Start as those of the master order, then follow every change on this account.
    # The SL is required: it can be moved but never removed
    sl: Mapped[Decimal] = mapped_column(PRICE)
    tp: Mapped[Decimal | None] = mapped_column(PRICE)

    status: Mapped[ChildOrderStatus] = mapped_column(
        str_enum(ChildOrderStatus, "status"),
        default=ChildOrderStatus.PENDING,
        server_default=ChildOrderStatus.PENDING.value,
    )
    # Why it was blocked, rejected or failed, or why the volume was capped
    reason: Mapped[str | None] = mapped_column(String(500))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")  # times sent

    # The broker's answer
    broker_order_id: Mapped[str | None] = mapped_column(String(64))
    position_id: Mapped[str | None] = mapped_column(String(64))
    fill_price: Mapped[Decimal | None] = mapped_column(PRICE)

    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    master: Mapped[MasterOrder] = relationship(back_populates="children")
    account: Mapped[Account] = relationship()

    def __repr__(self) -> str:
        return (
            f"ChildOrder(id={self.id}, master_id={self.master_id}, "
            f"account_id={self.account_id}, status={self.status})"
        )
