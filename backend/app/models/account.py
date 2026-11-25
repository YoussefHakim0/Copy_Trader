from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, Numeric, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, str_enum
from app.models.enums import AccountStatus, Platform, Program, SizingMode

if TYPE_CHECKING:
    from app.models.account_secret import AccountSecret


class Account(TimestampMixin, Base):
    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint("size_usd > 0", name="size_positive"),
        CheckConstraint("sizing_value > 0", name="sizing_value_positive"),
        CheckConstraint(
            "daily_loss_limit_pct > 0 AND daily_loss_limit_pct <= 100", name="daily_loss_range"
        ),
        CheckConstraint(
            "max_loss_limit_pct > 0 AND max_loss_limit_pct <= 100", name="max_loss_range"
        ),
        UniqueConstraint("platform", "broker_login", "broker_server"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(64), unique=True)  # e.g. "HS 100K #1"

    platform: Mapped[Platform] = mapped_column(str_enum(Platform, "platform"))
    program: Mapped[Program] = mapped_column(str_enum(Program, "program"))
    size_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    broker_login: Mapped[str] = mapped_column(String(64))  # account number, not a secret
    broker_server: Mapped[str | None] = mapped_column(String(128))

    sizing_mode: Mapped[SizingMode] = mapped_column(
        str_enum(SizingMode, "sizing_mode"), default=SizingMode.RISK_PERCENT
    )
    sizing_value: Mapped[Decimal] = mapped_column(Numeric(10, 4))  # e.g. 1.0 = 1% risk
    daily_loss_limit_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    max_loss_limit_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2))

    # Safe defaults: a new account never trades until you turn it on
    enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    status: Mapped[AccountStatus] = mapped_column(
        str_enum(AccountStatus, "account_status"),
        default=AccountStatus.DISCONNECTED,
        server_default=AccountStatus.DISCONNECTED.value,
    )

    secrets: Mapped[list["AccountSecret"]] = relationship(
        back_populates="account", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:
        return f"Account(id={self.id}, label={self.label!r}, platform={self.platform})"