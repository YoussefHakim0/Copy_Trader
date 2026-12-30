"""add child order attempts

Revision ID: 389b2c1ce0e3
Revises: 8194fde04e95
Create Date: 2026-12-30 04:16:05.425769

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '389b2c1ce0e3'
down_revision: Union[str, Sequence[str], None] = '8194fde04e95'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Count how many times an order was sent to the broker."""
    op.add_column(
        "child_orders", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_child_orders_attempts_not_negative"), "child_orders", "attempts >= 0"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_child_orders_attempts_not_negative"), "child_orders", type_="check")
    op.drop_column("child_orders", "attempts")
