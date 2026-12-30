"""Changes to an open trade: one MasterAction is what you asked for (move the SL, close),
each ChildAction is that change on one account."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, str_enum
from app.models.enums import ActionKind, ChildActionStatus, MasterActionStatus
from app.models.order import ChildOrder, MasterOrder

# none_as_null: "no result yet" is a normal empty field, not the JSON word null
JSON_DATA = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class MasterAction(TimestampMixin, Base):
    __tablename__ = "master_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    master_id: Mapped[int] = mapped_column(
        ForeignKey("master_orders.id", ondelete="RESTRICT"), index=True
    )
    kind: Mapped[ActionKind] = mapped_column(str_enum(ActionKind, "kind"))
    # Prices and fractions as text, so no digit gets lost: {"sl": "1.0850"}
    params: Mapped[dict[str, Any]] = mapped_column(JSON_DATA, default=dict)
    # Made up by the dashboard for each click, so a double-click can't close twice
    request_key: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[MasterActionStatus] = mapped_column(
        str_enum(MasterActionStatus, "status"),
        default=MasterActionStatus.PENDING,
        server_default=MasterActionStatus.PENDING.value,
    )

    master: Mapped[MasterOrder] = relationship()
    # passive_deletes="all": the database refuses to delete an action that has children
    children: Mapped[list[ChildAction]] = relationship(
        back_populates="action", passive_deletes="all", order_by="ChildAction.id"
    )

    def __repr__(self) -> str:
        return f"MasterAction(id={self.id}, {self.kind}, status={self.status})"


class ChildAction(TimestampMixin, Base):
    __tablename__ = "child_actions"
    __table_args__ = (
        UniqueConstraint("action_id", "child_id"),  # once per copy
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint(
            "status NOT IN ('skipped', 'failed') OR reason IS NOT NULL", name="reason_required"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    action_id: Mapped[int] = mapped_column(ForeignKey("master_actions.id", ondelete="RESTRICT"))
    child_id: Mapped[int] = mapped_column(
        ForeignKey("child_orders.id", ondelete="RESTRICT"), index=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)  # "<action>:<child>"
    status: Mapped[ChildActionStatus] = mapped_column(
        str_enum(ChildActionStatus, "status"),
        default=ChildActionStatus.PENDING,
        server_default=ChildActionStatus.PENDING.value,
    )
    # Why it was skipped or failed, or why more was closed than asked
    reason: Mapped[str | None] = mapped_column(String(500))
    # The plan, saved BEFORE sending (e.g. volume_before and volume_after), and later the
    # broker's answer. With the plan we can check at the broker if it was carried out.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON_DATA)
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")  # times sent
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    action: Mapped[MasterAction] = relationship(back_populates="children")
    child: Mapped[ChildOrder] = relationship()

    def __repr__(self) -> str:
        return (
            f"ChildAction(id={self.id}, action_id={self.action_id}, "
            f"child_id={self.child_id}, status={self.status})"
        )
