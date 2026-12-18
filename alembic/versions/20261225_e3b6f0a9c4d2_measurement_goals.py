"""users.measurement_goals: what a user is aiming for with each measurement kind ("lose",
"gain" or "keep"); empty until they pick one

Revision ID: e3b6f0a9c4d2
Revises: d7a2c9e5f1b8
Create Date: 2026-12-25 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "e3b6f0a9c4d2"
down_revision: str | Sequence[str] | None = "d7a2c9e5f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "measurement_goals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "measurement_goals")
