"""webhook pausing

Revision ID: 7b2e4d1c8a55
Revises: 3f1c2a7b9d40
Create Date: 2026-12-09 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7b2e4d1c8a55"
down_revision: str | Sequence[str] | None = "3f1c2a7b9d40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "webhooks", sa.Column("failed_deliveries", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column("webhooks", sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("webhooks", "paused_at")
    op.drop_column("webhooks", "failed_deliveries")
