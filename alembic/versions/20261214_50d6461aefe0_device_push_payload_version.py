"""device push payload version

Revision ID: 50d6461aefe0
Revises: 8e4b2d6f1a37
Create Date: 2026-12-14 20:37:46.383203

The newest push payload version a phone's app says it reads. Nullable: apps that don't say
(every one before this) are unknown, and get notifications as before.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "50d6461aefe0"
down_revision: str | Sequence[str] | None = "8e4b2d6f1a37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("devices", sa.Column("push_payload_version", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("devices", "push_payload_version")
