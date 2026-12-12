"""activity unlisted_at

Revision ID: 9c41e7d2b5a3
Revises: 3b6d2f8a1c94
Create Date: 2026-12-12 02:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c41e7d2b5a3"
down_revision: str | Sequence[str] | None = "3b6d2f8a1c94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Empty for what's stored: only a sync that didn't list one (STRAVA_FORGET_UNLISTED) sets it.
    op.add_column(
        "strava_activities", sa.Column("unlisted_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("strava_activities", "unlisted_at")
