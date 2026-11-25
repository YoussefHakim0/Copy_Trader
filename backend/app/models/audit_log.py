from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, str_enum
from app.models.enums import AuditResult


class AuditLog(Base):
    """Append-only record of everything that happens. Locked down in step 10."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True
    )
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    actor: Mapped[str] = mapped_column(String(64))  # "user:1", "system", "worker:3"
    action: Mapped[str] = mapped_column(String(64), index=True)  # "login", "order.place"
    target: Mapped[str | None] = mapped_column(String(128))  # "account:3", "order:42"
    ip: Mapped[str | None] = mapped_column(String(45))
    result: Mapped[AuditResult] = mapped_column(str_enum(AuditResult, "audit_result"))
    details: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), default=dict
    )