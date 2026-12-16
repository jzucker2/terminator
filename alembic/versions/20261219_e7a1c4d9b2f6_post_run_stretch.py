"""post-run stretch: the user's switch and window, its last reminder, and deleted or moved
activities' starts (so GET /changes can send the runs before them again)

Revision ID: e7a1c4d9b2f6
Revises: d5f2b8c7a3e1
Create Date: 2026-12-19 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "e7a1c4d9b2f6"
down_revision: str | Sequence[str] | None = "d5f2b8c7a3e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("stretch_reminders", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column(
        "users",
        sa.Column("stretch_window_h", sa.Integer(), server_default="3", nullable=False),
    )
    op.add_column(
        "users",
        sa.Column("run_stretch_notified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("deletions", sa.Column("at", sa.DateTime(timezone=True), nullable=True))
    # Activities now record their start too; measurements keep record_deleted_ids.
    op.execute(
        """
        CREATE FUNCTION record_deleted_activities() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO deletions (user_id, kind, item, at)
          SELECT o.user_id, TG_ARGV[0], o.id::text, o.start_date FROM old_rows o
          WHERE EXISTS (SELECT 1 FROM users u WHERE u.id = o.user_id);
          RETURN NULL;
        END $$
        """
    )
    op.execute("DROP TRIGGER strava_activities_deleted ON strava_activities")
    op.execute(
        "CREATE TRIGGER strava_activities_deleted AFTER DELETE ON strava_activities "
        "REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION record_deleted_activities('activity')"
    )
    # An activity whose start changed: its old start (`moved`), so a run it was a stretch for
    # is sent again too. Rare (an edit of the start on Strava), so once per row.
    op.execute(
        """
        CREATE FUNCTION record_moved_activity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO deletions (user_id, kind, item, at)
          VALUES (OLD.user_id, 'moved', OLD.id::text, OLD.start_date);
          RETURN NULL;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER strava_activities_moved AFTER UPDATE OF start_date ON strava_activities "
        "FOR EACH ROW WHEN (OLD.start_date IS DISTINCT FROM NEW.start_date "
        "AND OLD.start_date IS NOT NULL) EXECUTE FUNCTION record_moved_activity()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER strava_activities_moved ON strava_activities")
    op.execute("DROP FUNCTION record_moved_activity()")
    op.execute("DELETE FROM deletions WHERE kind = 'moved'")
    op.execute("DROP TRIGGER strava_activities_deleted ON strava_activities")
    op.execute(
        "CREATE TRIGGER strava_activities_deleted AFTER DELETE ON strava_activities "
        "REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION record_deleted_ids('activity')"
    )
    op.execute("DROP FUNCTION record_deleted_activities()")
    op.drop_column("deletions", "at")
    op.drop_column("users", "run_stretch_notified_at")
    op.drop_column("users", "stretch_window_h")
    op.drop_column("users", "stretch_reminders")
