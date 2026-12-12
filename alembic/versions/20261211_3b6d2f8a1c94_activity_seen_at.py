"""activity seen_at

Revision ID: 3b6d2f8a1c94
Revises: 7f0199cf077d
Create Date: 2026-12-11 23:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3b6d2f8a1c94"
down_revision: str | Sequence[str] | None = "7f0199cf077d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Empty for what's stored: the next sync that lists them sets it.
    op.add_column(
        "strava_activities", sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("strava_activities", "seen_at")
