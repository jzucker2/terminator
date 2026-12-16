"""notification kinds: a switch and a last-sent time for each

Revision ID: b7e1f3a9c2d4
Revises: a4c8e2d1f6b9
Create Date: 2026-12-16 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e1f3a9c2d4"
down_revision: str | Sequence[str] | None = "a4c8e2d1f6b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("run_shoes", "run_rename", "workout", "yoga")


def upgrade() -> None:
    for kind in KINDS:
        op.add_column(
            "users",
            sa.Column(f"notify_{kind}", sa.Boolean(), server_default=sa.true(), nullable=False),
        )
    for kind in KINDS:
        op.add_column(
            "users", sa.Column(f"{kind}_notified_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    for kind in KINDS:
        op.drop_column("users", f"{kind}_notified_at")
        op.drop_column("users", f"notify_{kind}")
