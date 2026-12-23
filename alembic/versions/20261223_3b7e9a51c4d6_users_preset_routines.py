"""users.preset_routines: the routine picked for each name preset

Revision ID: 3b7e9a51c4d6
Revises: 8d1f4b7e2c90
Create Date: 2026-12-23 01:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3b7e9a51c4d6"
down_revision: str | Sequence[str] | None = "8d1f4b7e2c90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("preset_routines", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "preset_routines")
