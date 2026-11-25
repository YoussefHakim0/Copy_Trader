from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, LargeBinary, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.crypto import EncryptedSecret
from app.models.base import Base, TimestampMixin, str_enum
from app.models.enums import SecretKind

if TYPE_CHECKING:
    from app.models.account import Account


def secret_context(account_id: int | None, kind: SecretKind) -> str:
    """The encryption context that binds a secret to one account and one kind."""
    if account_id is None:
        raise ValueError("save the account first: its id is part of the encryption context")
    return f"account:{account_id}:{kind.value}"


class AccountSecret(TimestampMixin, Base):
    __tablename__ = "account_secrets"
    __table_args__ = (UniqueConstraint("account_id", "kind"),)  # one secret per kind

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[SecretKind] = mapped_column(str_enum(SecretKind, "secret_kind"))

    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    wrapped_data_key: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int]

    account: Mapped["Account"] = relationship(back_populates="secrets")

    @property
    def context(self) -> str:
        return secret_context(self.account_id, self.kind)

    def store(self, enc: EncryptedSecret) -> None:
        self.ciphertext = enc.ciphertext
        self.wrapped_data_key = enc.wrapped_data_key
        self.key_version = enc.key_version

    def load(self) -> EncryptedSecret:
        return EncryptedSecret(self.ciphertext, self.wrapped_data_key, self.key_version)

    def __repr__(self) -> str:  # never include ciphertext
        return f"AccountSecret(account_id={self.account_id}, kind={self.kind})"