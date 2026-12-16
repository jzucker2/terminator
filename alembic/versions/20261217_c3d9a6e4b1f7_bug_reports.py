"""bug reports

Revision ID: c3d9a6e4b1f7
Revises: b7e1f3a9c2d4
Create Date: 2026-12-17 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "c3d9a6e4b1f7"
down_revision: str | Sequence[str] | None = "b7e1f3a9c2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bug_reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("summary", sqlmodel.sql.sqltypes.AutoString(length=4000), nullable=False),
        sa.Column("report", sa.Text(), nullable=False),
        sa.Column("app_version", sqlmodel.sql.sqltypes.AutoString(length=50), nullable=True),
        sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "client_id", name="uq_bug_reports_client"),
    )
    op.create_index(op.f("ix_bug_reports_user_id"), "bug_reports", ["user_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_bug_reports_user_id"), table_name="bug_reports")
    op.drop_table("bug_reports")
