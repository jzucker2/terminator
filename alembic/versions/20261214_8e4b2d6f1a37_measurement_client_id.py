"""measurement client id

Revision ID: 8e4b2d6f1a37
Revises: 5c3e8b1f2a90
Create Date: 2026-12-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "8e4b2d6f1a37"
down_revision: str | Sequence[str] | None = "5c3e8b1f2a90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "apple_health_measurements",
        sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
    )
    op.create_unique_constraint(
        "uq_apple_health_measurements_client",
        "apple_health_measurements",
        ["user_id", "client_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_apple_health_measurements_client", "apple_health_measurements", type_="unique"
    )
    op.drop_column("apple_health_measurements", "client_id")
