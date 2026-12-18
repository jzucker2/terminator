"""users.time_zone: a user's own time zone for today, this week and the rest (null: the
server's TIMEZONE)

Revision ID: d7a2c9e5f1b8
Revises: c4e8a1f6d2b7
Create Date: 2026-12-24 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "d7a2c9e5f1b8"
down_revision: str | Sequence[str] | None = "c4e8a1f6d2b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("time_zone", sqlmodel.sql.sqltypes.AutoString(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "time_zone")
