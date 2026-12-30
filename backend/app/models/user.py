from datetime import datetime

from sqlalchemy import BigInteger, DateTime, LargeBinary, String, false
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))  # Argon2id hash (step 11)

    # 2FA secret, encrypted with the KeyRing (step 12)
    totp_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    totp_wrapped_key: Mapped[bytes | None] = mapped_column(LargeBinary)
    totp_key_version: Mapped[int | None]
    totp_enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Time step of the last accepted code: this code and older ones are refused
    totp_last_used_step: Mapped[int | None] = mapped_column(BigInteger)

    # Brute-force protection (step 13)
    failed_login_count: Mapped[int] = mapped_column(default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:  # never include the hash or 2FA data
        return f"User(id={self.id}, email={self.email!r})"