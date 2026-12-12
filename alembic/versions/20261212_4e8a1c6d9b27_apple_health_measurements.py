"""apple health measurements

Revision ID: 4e8a1c6d9b27
Revises: 9c41e7d2b5a3
Create Date: 2026-12-12 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "4e8a1c6d9b27"
down_revision: str | Sequence[str] | None = "9c41e7d2b5a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "apple_health_measurements",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(length=40), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(length=12), nullable=False),
        sa.Column("sample_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
        sa.Column("source_name", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "sample_id", name="uq_apple_health_measurements_sample"),
    )
    op.create_index(
        op.f("ix_apple_health_measurements_user_id"),
        "apple_health_measurements",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_apple_health_measurements_kind",
        "apple_health_measurements",
        ["user_id", "kind", "measured_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_apple_health_measurements_kind", table_name="apple_health_measurements")
    op.drop_index(
        op.f("ix_apple_health_measurements_user_id"), table_name="apple_health_measurements"
    )
    op.drop_table("apple_health_measurements")
