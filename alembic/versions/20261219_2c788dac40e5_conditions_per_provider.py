"""weather and air quality: a row per activity and source (`provider`), and users' choice of
Open-Meteo as well (`look_up_open_meteo`)

Existing rows are NWS's and AirNow's, the only sources until now.

Revision ID: 2c788dac40e5
Revises: b5d1e8a3c7f2
Create Date: 2026-12-19 23:23:26.760768

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op


revision: str = "2c788dac40e5"
down_revision: str | Sequence[str] | None = "b5d1e8a3c7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table, provider in (("activity_weather", "nws"), ("activity_air_quality", "airnow")):
        # Filled in for the rows there are, then no default: the app always sets it.
        op.add_column(
            table,
            sa.Column(
                "provider",
                sqlmodel.sql.sqltypes.AutoString(length=20),
                nullable=False,
                server_default=provider,
            ),
        )
        op.alter_column(table, "provider", server_default=None)
        op.drop_constraint(op.f(f"{table}_activity_id_key"), table, type_="unique")
        op.create_unique_constraint(f"uq_{table}_provider", table, ["activity_id", "provider"])
    op.alter_column("activity_weather", "station_id", existing_type=sa.VARCHAR(), nullable=True)
    op.add_column(
        "users",
        sa.Column(
            "look_up_open_meteo", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "look_up_open_meteo")
    for table, provider in (("activity_weather", "nws"), ("activity_air_quality", "airnow")):
        # One row per activity again: only the source there was before.
        op.execute(sa.text(f"DELETE FROM {table} WHERE provider <> :p").bindparams(p=provider))
        op.drop_constraint(f"uq_{table}_provider", table, type_="unique")
        op.create_unique_constraint(op.f(f"{table}_activity_id_key"), table, ["activity_id"])
        op.drop_column(table, "provider")
    op.alter_column("activity_weather", "station_id", existing_type=sa.VARCHAR(), nullable=False)
