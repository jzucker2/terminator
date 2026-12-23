"""GET /changes sends exercises and workouts: deleted ones are recorded (`exercise`, `workout`),
a workout whose activity goes counts as changed, and an index for those changed since a time

Revision ID: 6c2f8e0b9a17
Revises: 3b7e9a51c4d6
Create Date: 2026-12-26 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op


revision: str = "6c2f8e0b9a17"
down_revision: str | Sequence[str] | None = "3b7e9a51c4d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_workouts_changed", "workouts", ["user_id", "updated_at"])
    op.execute(
        "CREATE TRIGGER workouts_deleted AFTER DELETE ON workouts "
        "REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION record_deleted_ids('workout')"
    )
    # By the id it's known by: the library's, for a user's version of one of its items.
    op.execute(
        """
        CREATE FUNCTION record_deleted_exercises() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO deletions (user_id, kind, item)
          SELECT o.user_id, TG_ARGV[0], coalesce(o.library_id, o.id)::text FROM old_rows o
          WHERE EXISTS (SELECT 1 FROM users u WHERE u.id = o.user_id);
          RETURN NULL;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER exercises_deleted AFTER DELETE ON exercises "
        "REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION record_deleted_exercises('exercise')"
    )
    # Deleting an activity takes it off its workout (ON DELETE SET NULL), which nothing in the
    # app sees happen.
    op.execute(
        """
        CREATE FUNCTION touch_detached_workout() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          NEW.updated_at := greatest(NEW.updated_at, now());
          RETURN NEW;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER workouts_detached BEFORE UPDATE OF activity_id ON workouts "
        "FOR EACH ROW WHEN (OLD.activity_id IS NOT NULL AND NEW.activity_id IS NULL) "
        "EXECUTE FUNCTION touch_detached_workout()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER workouts_detached ON workouts")
    op.execute("DROP FUNCTION touch_detached_workout()")
    op.execute("DROP TRIGGER exercises_deleted ON exercises")
    op.execute("DROP FUNCTION record_deleted_exercises()")
    op.execute("DROP TRIGGER workouts_deleted ON workouts")
    op.execute("DELETE FROM deletions WHERE kind IN ('exercise', 'workout')")
    op.drop_index("ix_workouts_changed", table_name="workouts")
