"""bug reports: who wrote one (`source`: a person, or the app from a crash report)

Existing reports were all written by people.

Revision ID: 7d41c2e9b8a5
Revises: 2c788dac40e5
Create Date: 2026-12-20 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "7d41c2e9b8a5"
down_revision: str | Sequence[str] | None = "2c788dac40e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Filled in for the rows there are, then no default: the app always sets it.
    op.add_column(
        "bug_reports",
        sa.Column(
            "source",
            sqlmodel.sql.sqltypes.AutoString(length=20),
            nullable=False,
            server_default="user",
        ),
    )
    op.alter_column("bug_reports", "source", server_default=None)


def downgrade() -> None:
    op.drop_column("bug_reports", "source")
