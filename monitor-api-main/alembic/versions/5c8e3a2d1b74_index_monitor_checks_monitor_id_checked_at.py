"""replace monitor_checks.monitor_id index with (monitor_id, checked_at)

Revision ID: 5c8e3a2d1b74
Revises: 4b7d2e1f9a63
Create Date: 2026-11-30 18:40:00.000000

The composite index serves the scheduler's "latest check per monitor" lookup
and every query that filters by monitor_id, so the single-column index becomes
redundant and is dropped.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "5c8e3a2d1b74"
down_revision: Union[str, Sequence[str], None] = "4b7d2e1f9a63"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Create the new index before dropping the old one, so the FK on
    # monitor_id is never left without an index (required by MySQL).
    op.create_index(
        "ix_monitor_checks_monitor_id_checked_at",
        "monitor_checks",
        ["monitor_id", "checked_at"],
        unique=False,
    )
    op.drop_index("ix_monitor_checks_monitor_id", table_name="monitor_checks")


def downgrade() -> None:
    op.create_index(
        "ix_monitor_checks_monitor_id",
        "monitor_checks",
        ["monitor_id"],
        unique=False,
    )
    op.drop_index("ix_monitor_checks_monitor_id_checked_at", table_name="monitor_checks")
