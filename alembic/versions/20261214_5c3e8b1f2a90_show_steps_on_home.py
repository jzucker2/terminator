"""show steps on home

Revision ID: 5c3e8b1f2a90
Revises: 2f9c4e1a7b63
Create Date: 2026-12-14 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5c3e8b1f2a90"
down_revision: str | Sequence[str] | None = "2f9c4e1a7b63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("show_steps_on_home", sa.Boolean(), server_default=sa.true(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "show_steps_on_home")
