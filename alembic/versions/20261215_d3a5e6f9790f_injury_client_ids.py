"""injury and check-in client ids

Revision ID: d3a5e6f9790f
Revises: 50d6461aefe0
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "d3a5e6f9790f"
down_revision: str | Sequence[str] | None = "50d6461aefe0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "injuries",
        sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
    )
    op.create_unique_constraint("uq_injuries_client", "injuries", ["user_id", "client_id"])
    op.add_column(
        "injury_check_ins",
        sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
    )
    op.create_unique_constraint(
        "uq_injury_check_ins_client", "injury_check_ins", ["injury_id", "client_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_injury_check_ins_client", "injury_check_ins", type_="unique")
    op.drop_column("injury_check_ins", "client_id")
    op.drop_constraint("uq_injuries_client", "injuries", type_="unique")
    op.drop_column("injuries", "client_id")
