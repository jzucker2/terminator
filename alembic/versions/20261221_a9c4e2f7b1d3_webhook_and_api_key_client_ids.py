"""webhooks and API keys: a client's own id (`client_id`), so a retry doesn't add another

Revision ID: a9c4e2f7b1d3
Revises: f3b8d1a6c2e9
Create Date: 2026-12-21 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "a9c4e2f7b1d3"
down_revision: str | Sequence[str] | None = "f3b8d1a6c2e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("webhooks", sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True))
    op.create_unique_constraint("uq_webhooks_client", "webhooks", ["user_id", "client_id"])
    op.add_column("api_keys", sa.Column("client_id", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=True))
    op.create_unique_constraint("uq_api_keys_client", "api_keys", ["user_id", "client_id"])


def downgrade() -> None:
    op.drop_constraint("uq_api_keys_client", "api_keys", type_="unique")
    op.drop_column("api_keys", "client_id")
    op.drop_constraint("uq_webhooks_client", "webhooks", type_="unique")
    op.drop_column("webhooks", "client_id")
