"""changes since a time: deletions recorded by triggers, and indexes on updated_at

Revision ID: d5f2b8c7a3e1
Revises: c3d9a6e4b1f7
Create Date: 2026-12-18 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "d5f2b8c7a3e1"
down_revision: str | Sequence[str] | None = "c3d9a6e4b1f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, kind recorded, the function that records it)
TRIGGERS = (
    ("strava_activities", "activity", "record_deleted_ids"),
    ("apple_health_measurements", "measurement", "record_deleted_ids"),
    ("apple_health_daily", "day", "record_deleted_days"),
)


def upgrade() -> None:
    op.create_table(
        "deletions",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(length=20), nullable=False),
        sa.Column("item", sqlmodel.sql.sqltypes.AutoString(length=40), nullable=False),
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_deletions_user_deleted", "deletions", ["user_id", "deleted_at"])
    op.create_index("ix_deletions_deleted_at", "deletions", ["deleted_at"])
    op.create_index("ix_strava_activities_changed", "strava_activities", ["user_id", "updated_at"])
    op.create_index(
        "ix_apple_health_measurements_changed",
        "apple_health_measurements",
        ["user_id", "updated_at"],
    )
    op.create_index(
        "ix_apple_health_daily_changed", "apple_health_daily", ["user_id", "updated_at"]
    )
    # Once per statement, with every row it deleted (a whole unlink is one insert). Rows of a
    # user whose account is going aren't recorded: the account's deletions go with it.
    op.execute(
        """
        CREATE FUNCTION record_deleted_ids() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO deletions (user_id, kind, item)
          SELECT o.user_id, TG_ARGV[0], o.id::text FROM old_rows o
          WHERE EXISTS (SELECT 1 FROM users u WHERE u.id = o.user_id);
          RETURN NULL;
        END $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION record_deleted_days() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO deletions (user_id, kind, item)
          SELECT DISTINCT o.user_id, TG_ARGV[0], o.day::text FROM old_rows o
          WHERE EXISTS (SELECT 1 FROM users u WHERE u.id = o.user_id);
          RETURN NULL;
        END $$
        """
    )
    for table, kind, function in TRIGGERS:
        op.execute(
            f"CREATE TRIGGER {table}_deleted AFTER DELETE ON {table} "
            f"REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT "
            f"EXECUTE FUNCTION {function}('{kind}')"
        )


def downgrade() -> None:
    for table, _, _ in TRIGGERS:
        op.execute(f"DROP TRIGGER {table}_deleted ON {table}")
    op.execute("DROP FUNCTION record_deleted_days()")
    op.execute("DROP FUNCTION record_deleted_ids()")
    op.drop_index("ix_apple_health_daily_changed", table_name="apple_health_daily")
    op.drop_index("ix_apple_health_measurements_changed", table_name="apple_health_measurements")
    op.drop_index("ix_strava_activities_changed", table_name="strava_activities")
    op.drop_index("ix_deletions_deleted_at", table_name="deletions")
    op.drop_index("ix_deletions_user_deleted", table_name="deletions")
    op.drop_table("deletions")
