"""injuries and check-ins

Revision ID: 7f0199cf077d
Revises: 9c4a7e2b5f13
Create Date: 2026-12-11 10:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "7f0199cf077d"
down_revision: str | Sequence[str] | None = "9c4a7e2b5f13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "injuries",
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
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=False),
        sa.Column("body_part", sqlmodel.sql.sqltypes.AutoString(length=50), nullable=True),
        sa.Column("side", sqlmodel.sql.sqltypes.AutoString(length=5), nullable=True),
        sa.Column("started_on", sa.Date(), nullable=False),
        sa.Column("ended_on", sa.Date(), nullable=True),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_injuries_user_id"), "injuries", ["user_id"], unique=False)
    op.create_table(
        "injury_check_ins",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("injury_id", sa.Uuid(), nullable=False),
        sa.Column("checked_on", sa.Date(), nullable=False),
        sa.Column("pain", sa.Integer(), nullable=True),
        sa.Column("feeling", sqlmodel.sql.sqltypes.AutoString(length=10), nullable=True),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["injury_id"], ["injuries.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_injury_check_ins_injury_id"), "injury_check_ins", ["injury_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_injury_check_ins_injury_id"), table_name="injury_check_ins")
    op.drop_table("injury_check_ins")
    op.drop_index(op.f("ix_injuries_user_id"), table_name="injuries")
    op.drop_table("injuries")
