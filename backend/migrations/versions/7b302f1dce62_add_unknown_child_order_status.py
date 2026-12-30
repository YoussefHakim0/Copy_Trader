"""add unknown child order status

Revision ID: 7b302f1dce62
Revises: 389b2c1ce0e3
Create Date: 2026-12-30 06:02:11.798875

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7b302f1dce62'
down_revision: Union[str, Sequence[str], None] = '389b2c1ce0e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


OLD_STATUSES = "'pending', 'blocked', 'queued', 'sent', 'filled', 'rejected', 'failed', 'closed'"
NEW_STATUSES = OLD_STATUSES.replace("'sent',", "'sent', 'unknown',")
OLD_WITH_VOLUME = "'queued', 'sent', 'filled', 'closed'"
NEW_WITH_VOLUME = OLD_WITH_VOLUME.replace("'sent',", "'sent', 'unknown',")


def _replace_rules(statuses: str, with_volume: str) -> None:
    status_rule = op.f("ck_child_orders_status")
    volume_rule = op.f("ck_child_orders_volume_required")
    op.drop_constraint(status_rule, "child_orders", type_="check")
    op.create_check_constraint(status_rule, "child_orders", f"status IN ({statuses})")
    op.drop_constraint(volume_rule, "child_orders", type_="check")
    op.create_check_constraint(
        volume_rule, "child_orders", f"status NOT IN ({with_volume}) OR volume IS NOT NULL"
    )


def upgrade() -> None:
    """Allow the status "unknown": sent, but we don't know if it was executed."""
    _replace_rules(NEW_STATUSES, NEW_WITH_VOLUME)


def downgrade() -> None:
    # The old version has no "unknown": it called these failed/unknown_outcome
    op.execute(
        "UPDATE child_orders SET status = 'failed', reason = 'unknown_outcome'"
        " WHERE status = 'unknown'"
    )
    _replace_rules(OLD_STATUSES, OLD_WITH_VOLUME)
