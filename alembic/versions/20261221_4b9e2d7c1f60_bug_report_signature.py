"""bug reports: which crash one is (`signature`), so Admin shows repeats as one

Revision ID: 4b9e2d7c1f60
Revises: 7d41c2e9b8a5
Create Date: 2026-12-21 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "4b9e2d7c1f60"
down_revision: str | Sequence[str] | None = "7d41c2e9b8a5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "bug_reports",
        sa.Column("signature", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bug_reports", "signature")
