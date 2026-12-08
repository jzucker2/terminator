"""rename activities to strava_activities

The table only ever held Strava activities (it requires a unique strava_id). Other data
sources get their own tables. Written by hand: autogenerate would drop and recreate the
table, losing its rows. Renames keep every row, and the index and constraint names follow
the table so `alembic check` matches the model.

Revision ID: a0c3c37faab3
Revises: f6ed671c9f71
Create Date: 2026-12-07 20:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "a0c3c37faab3"
down_revision: str | Sequence[str] | None = "f6ed671c9f71"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD, NEW = "activities", "strava_activities"
INDEXED = ("athlete_id", "sport_type", "start_date", "strava_id", "user_id")


def _rename(src: str, dst: str) -> None:
    op.rename_table(src, dst)
    for column in INDEXED:
        op.execute(f"ALTER INDEX ix_{src}_{column} RENAME TO ix_{dst}_{column}")
    op.execute(f"ALTER TABLE {dst} RENAME CONSTRAINT {src}_pkey TO {dst}_pkey")
    op.execute(f"ALTER TABLE {dst} RENAME CONSTRAINT {src}_user_id_fkey TO {dst}_user_id_fkey")


def upgrade() -> None:
    _rename(OLD, NEW)


def downgrade() -> None:
    _rename(NEW, OLD)
