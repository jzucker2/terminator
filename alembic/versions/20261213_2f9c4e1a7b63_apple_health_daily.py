"""apple health daily totals, daily step goal

Revision ID: 2f9c4e1a7b63
Revises: 7d2e5b9a4c18
Create Date: 2026-12-13 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "2f9c4e1a7b63"
down_revision: str | Sequence[str] | None = "7d2e5b9a4c18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "apple_health_daily",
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
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "kind", "day", name="uq_apple_health_daily_day"),
    )
    op.create_index(
        op.f("ix_apple_health_daily_user_id"), "apple_health_daily", ["user_id"], unique=False
    )
    op.add_column("users", sa.Column("daily_step_goal", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "daily_step_goal")
    op.drop_index(op.f("ix_apple_health_daily_user_id"), table_name="apple_health_daily")
    op.drop_table("apple_health_daily")
