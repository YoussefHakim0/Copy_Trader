"""add totp last used step

Revision ID: 4f4c87045386
Revises: a52d160f29af
Create Date: 2026-12-30 02:48:11.480827

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4f4c87045386'
down_revision: Union[str, Sequence[str], None] = 'a52d160f29af'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Remember the last used 2FA time step, so a code can't be used twice."""
    op.add_column("users", sa.Column("totp_last_used_step", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "totp_last_used_step")
