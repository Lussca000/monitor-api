"""cascade delete monitor_checks when a monitor is deleted

Revision ID: 3a1f0c9e7b42
Revises: 2170cd498b76
Create Date: 2026-11-30 17:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "3a1f0c9e7b42"
down_revision: Union[str, Sequence[str], None] = "2170cd498b76"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# The FK created in revision 2 has no explicit name. SQLite reports it as
# unnamed, so batch mode needs a naming convention to be able to drop it.
NAMING_CONVENTION = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}
FK_NAME = "fk_monitor_checks_monitor_id_monitors"


def _existing_fk_name() -> str:
    inspector = sa.inspect(op.get_bind())
    for fk in inspector.get_foreign_keys("monitor_checks"):
        if fk["referred_table"] == "monitors" and fk["constrained_columns"] == ["monitor_id"]:
            return fk["name"] or FK_NAME
    return FK_NAME


def _replace_fk(ondelete: str | None) -> None:
    old_fk_name = _existing_fk_name()
    with op.batch_alter_table(
        "monitor_checks", naming_convention=NAMING_CONVENTION
    ) as batch_op:
        batch_op.drop_constraint(old_fk_name, type_="foreignkey")
        batch_op.create_foreign_key(
            FK_NAME,
            "monitors",
            ["monitor_id"],
            ["id"],
            ondelete=ondelete,
        )


def upgrade() -> None:
    """Remove orphan checks and recreate the FK with ON DELETE CASCADE."""
    op.execute(
        "DELETE FROM monitor_checks "
        "WHERE monitor_id NOT IN (SELECT id FROM monitors)"
    )
    _replace_fk(ondelete="CASCADE")


def downgrade() -> None:
    """Recreate the FK without cascade."""
    _replace_fk(ondelete=None)
