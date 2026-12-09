"""details gone at

Revision ID: 5d8e1f3a6c27
Revises: 7b2e4d1c8a55
Create Date: 2026-12-09 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d8e1f3a6c27"
down_revision: str | Sequence[str] | None = "7b2e4d1c8a55"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "strava_activities", sa.Column("details_gone_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("strava_activities", "details_gone_at")
