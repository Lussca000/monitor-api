"""add atomic monitor state, webhook outbox, leases and retention indexes

Revision ID: 6d9f4b3e2c85
Revises: 5c8e3a2d1b74
Create Date: 2026-11-30 19:10:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "6d9f4b3e2c85"
down_revision: Union[str, Sequence[str], None] = "5c8e3a2d1b74"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING_CONVENTION = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}


def _monitor_user_fk_name() -> str:
    inspector = sa.inspect(op.get_bind())
    for foreign_key in inspector.get_foreign_keys("monitors"):
        if foreign_key["constrained_columns"] == ["user_id"]:
            return foreign_key["name"] or "fk_monitors_user_id_users"
    return "fk_monitors_user_id_users"


def _replace_monitor_user_fk(ondelete: str | None) -> None:
    old_name = _monitor_user_fk_name()
    with op.batch_alter_table("monitors", naming_convention=NAMING_CONVENTION) as batch_op:
        batch_op.drop_constraint(old_name, type_="foreignkey")
        batch_op.create_foreign_key(
            "fk_monitors_user_id_users", "users", ["user_id"], ["id"], ondelete=ondelete
        )


def upgrade() -> None:
    op.add_column("monitors", sa.Column("last_success", sa.Boolean(), nullable=True))
    op.add_column(
        "monitors",
        sa.Column("state_version", sa.Integer(), server_default="0", nullable=False),
    )
    op.execute(
        "UPDATE monitors SET "
        "last_success = (SELECT success FROM monitor_checks "
        "WHERE monitor_checks.monitor_id = monitors.id "
        "ORDER BY checked_at DESC, id DESC LIMIT 1), "
        "state_version = CASE WHEN EXISTS "
        "(SELECT 1 FROM monitor_checks WHERE monitor_checks.monitor_id = monitors.id) "
        "THEN 1 ELSE 0 END"
    )
    op.execute("UPDATE monitors SET interval_seconds = 10 WHERE interval_seconds < 10")
    op.execute("UPDATE monitors SET timeout_seconds = 30 WHERE timeout_seconds > 30")
    _replace_monitor_user_fk(ondelete="CASCADE")

    op.create_table(
        "webhook_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("monitor_id", sa.Integer(), nullable=False),
        sa.Column("event", sa.String(50), nullable=False),
        sa.Column("webhook_url", sa.String(2048), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("claim_token", sa.String(64), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["monitor_id"], ["monitors.id"],
            name="fk_webhook_events_monitor_id_monitors", ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_webhook_events_status_created_at",
        "webhook_events", ["status", "created_at"], unique=False,
    )
    op.create_index(
        "ix_webhook_events_finished_at", "webhook_events", ["finished_at"], unique=False
    )

    op.create_table(
        "service_leases",
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("name"),
    )

    op.create_index(
        "ix_monitor_checks_checked_at", "monitor_checks", ["checked_at"], unique=False
    )
    op.create_index(
        "ix_refresh_tokens_expires_at", "refresh_tokens", ["expires_at"], unique=False
    )
    op.create_index(
        "ix_refresh_tokens_revoked_at", "refresh_tokens", ["revoked_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_refresh_tokens_revoked_at", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_expires_at", table_name="refresh_tokens")
    op.drop_index("ix_monitor_checks_checked_at", table_name="monitor_checks")
    op.drop_table("service_leases")
    op.drop_index("ix_webhook_events_finished_at", table_name="webhook_events")
    op.drop_index("ix_webhook_events_status_created_at", table_name="webhook_events")
    op.drop_table("webhook_events")
    _replace_monitor_user_fk(ondelete=None)
    with op.batch_alter_table("monitors") as batch_op:
        batch_op.drop_column("state_version")
        batch_op.drop_column("last_success")
