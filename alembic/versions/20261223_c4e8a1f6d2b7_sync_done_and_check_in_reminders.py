"""notifications: a Strava sync finishing, and injury check-in reminders (switches, the hour,
when each was last sent)

Revision ID: c4e8a1f6d2b7
Revises: b6d3f9a2c8e4
Create Date: 2026-12-23 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "c4e8a1f6d2b7"
down_revision: str | Sequence[str] | None = "b6d3f9a2c8e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("sync_done_notified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("notify_sync_done", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "users",
        sa.Column("check_in_reminders", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "users",
        sa.Column("check_in_reminder_hour", sa.Integer(), server_default="19", nullable=False),
    )
    op.add_column(
        "users",
        sa.Column("check_in_notified_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "check_in_notified_at")
    op.drop_column("users", "check_in_reminder_hour")
    op.drop_column("users", "check_in_reminders")
    op.drop_column("users", "notify_sync_done")
    op.drop_column("users", "sync_done_notified_at")
