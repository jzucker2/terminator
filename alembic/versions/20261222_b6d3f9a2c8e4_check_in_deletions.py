"""GET /changes sends check-ins: deleted check-ins are recorded (`check_in`), and an index for
those added since a time

Revision ID: b6d3f9a2c8e4
Revises: a9c4e2f7b1d3
Create Date: 2026-12-22 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op


revision: str = "b6d3f9a2c8e4"
down_revision: str | Sequence[str] | None = "a9c4e2f7b1d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_injury_check_ins_changed", "injury_check_ins", ["injury_id", "created_at"]
    )
    # Check-ins have no user_id: it's their injury's. Only those whose injury is still there:
    # deleting an injury deletes its check-ins (a cascade, after the injury's row is gone), and
    # the app drops them with the injury, so they aren't recorded one by one; nor are a
    # deleted account's (its injuries go first).
    op.execute(
        """
        CREATE FUNCTION record_deleted_check_ins() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO deletions (user_id, kind, item)
          SELECT i.user_id, TG_ARGV[0], o.id::text
          FROM old_rows o JOIN injuries i ON i.id = o.injury_id;
          RETURN NULL;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER injury_check_ins_deleted AFTER DELETE ON injury_check_ins "
        "REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION record_deleted_check_ins('check_in')"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER injury_check_ins_deleted ON injury_check_ins")
    op.execute("DROP FUNCTION record_deleted_check_ins()")
    op.execute("DELETE FROM deletions WHERE kind = 'check_in'")
    op.drop_index("ix_injury_check_ins_changed", table_name="injury_check_ins")
