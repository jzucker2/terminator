"""user notification preferences

Revision ID: 7d2e5b9a4c18
Revises: 4e8a1c6d9b27
Create Date: 2026-12-13 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7d2e5b9a4c18"
down_revision: str | Sequence[str] | None = "4e8a1c6d9b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for column in ("notify_new_activities", "notify_always"):
        op.add_column(
            "users",
            sa.Column(column, sa.Boolean(), server_default=sa.false(), nullable=False),
        )


def downgrade() -> None:
    op.drop_column("users", "notify_always")
    op.drop_column("users", "notify_new_activities")
