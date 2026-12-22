"""workouts logged by hand, and their entries

Revision ID: c5509069fdbe
Revises: 0549db8152f1
Create Date: 2026-12-22 13:36:19.557597

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c5509069fdbe"
down_revision: str | Sequence[str] | None = "0549db8152f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workouts",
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
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("done_on", sa.Date(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(length=2000), nullable=True),
        sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
        sa.ForeignKeyConstraint(["activity_id"], ["strava_activities.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("activity_id", name="uq_workouts_activity"),
        sa.UniqueConstraint("user_id", "client_id", name="uq_workouts_client"),
    )
    op.create_index("ix_workouts_done", "workouts", ["user_id", "done_on"], unique=False)
    op.create_table(
        "workout_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workout_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("exercise_id", sa.Uuid(), nullable=False),
        sa.Column("exercise_name", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=False),
        sa.Column("exercise_kind", sqlmodel.sql.sqltypes.AutoString(length=10), nullable=False),
        sa.Column(
            "sets", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False
        ),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(length=500), nullable=True),
        sa.ForeignKeyConstraint(["workout_id"], ["workouts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_workout_entries_exercise_id"), "workout_entries", ["exercise_id"], unique=False
    )
    op.create_index(
        op.f("ix_workout_entries_workout_id"), "workout_entries", ["workout_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_workout_entries_workout_id"), table_name="workout_entries")
    op.drop_index(op.f("ix_workout_entries_exercise_id"), table_name="workout_entries")
    op.drop_table("workout_entries")
    op.drop_index("ix_workouts_done", table_name="workouts")
    op.drop_table("workouts")
