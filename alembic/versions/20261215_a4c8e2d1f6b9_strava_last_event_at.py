"""strava last event at

Revision ID: a4c8e2d1f6b9
Revises: 6b1e9c4f2a7d
Create Date: 2026-12-15 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4c8e2d1f6b9"
down_revision: str | Sequence[str] | None = "6b1e9c4f2a7d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "strava_accounts", sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("strava_accounts", "last_event_at")
