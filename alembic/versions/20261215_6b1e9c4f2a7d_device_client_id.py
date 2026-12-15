"""device client id

Revision ID: 6b1e9c4f2a7d
Revises: d3a5e6f9790f
Create Date: 2026-12-15 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "6b1e9c4f2a7d"
down_revision: str | Sequence[str] | None = "d3a5e6f9790f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "devices",
        sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True),
    )
    op.create_unique_constraint("uq_devices_client", "devices", ["user_id", "client_id"])


def downgrade() -> None:
    op.drop_constraint("uq_devices_client", "devices", type_="unique")
    op.drop_column("devices", "client_id")
