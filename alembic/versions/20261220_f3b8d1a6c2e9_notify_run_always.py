"""notify_run_always: a run's notifications for every run, not only when something's missing

Revision ID: f3b8d1a6c2e9
Revises: e7a1c4d9b2f6
Create Date: 2026-12-20 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "f3b8d1a6c2e9"
down_revision: str | Sequence[str] | None = "e7a1c4d9b2f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("notify_run_always", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "notify_run_always")
