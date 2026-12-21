"""weather and air quality: an index on `updated_at`, for GET /changes (an activity comes round
again once its conditions are stored or replaced)

Revision ID: 8c3f5a1e2d94
Revises: 4b9e2d7c1f60
Create Date: 2026-12-21 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op


revision: str = "8c3f5a1e2d94"
down_revision: str | Sequence[str] | None = "4b9e2d7c1f60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_activity_weather_updated_at", "activity_weather", ["updated_at"])
    op.create_index("ix_activity_air_quality_updated_at", "activity_air_quality", ["updated_at"])


def downgrade() -> None:
    op.drop_index("ix_activity_air_quality_updated_at", table_name="activity_air_quality")
    op.drop_index("ix_activity_weather_updated_at", table_name="activity_weather")
