"""details version

Revision ID: 9c4a7e2b5f13
Revises: 5d8e1f3a6c27
Create Date: 2026-12-09 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c4a7e2b5f13"
down_revision: str | Sequence[str] | None = "5d8e1f3a6c27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("strava_activities", sa.Column("details_version", sa.Integer(), nullable=True))
    # Details fetched so far are version 1 (DETAILS_VERSION when this column was added), so
    # they don't all count as missing. A literal, not the constant: a later bump mustn't
    # change what this migration does.
    op.execute(
        "UPDATE strava_activities SET details_version = 1 WHERE details_fetched_at IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("strava_activities", "details_version")
