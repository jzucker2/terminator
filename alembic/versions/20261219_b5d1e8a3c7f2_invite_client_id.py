"""invites: a client's own id (`client_id`), so a retry doesn't make another

Revision ID: b5d1e8a3c7f2
Revises: 4f596ed655b5
Create Date: 2026-12-19 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "b5d1e8a3c7f2"
down_revision: str | Sequence[str] | None = "4f596ed655b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("invites", sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True))
    op.create_unique_constraint("uq_invites_client", "invites", ["created_by", "client_id"])


def downgrade() -> None:
    op.drop_constraint("uq_invites_client", "invites", type_="unique")
    op.drop_column("invites", "client_id")
