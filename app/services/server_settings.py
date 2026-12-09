"""Server-wide switches superusers change at runtime (the server_settings table). Sync reads
for jobs, async reads and writes for the API and GUI. A key without a row has its default
from DEFAULTS, so a new switch needs no migration.
"""

import uuid
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import ServerSetting

WEATHER = "weather_enabled"  # NWS lookups for everyone (users still opt in)
AIR_QUALITY = "air_quality_enabled"  # AirNow lookups for everyone (likewise)
WEBHOOKS = "webhooks_enabled"  # outbound webhook deliveries for everyone (users add their own)
DEFAULTS: dict[str, Any] = {WEATHER: True, AIR_QUALITY: True, WEBHOOKS: True}


def _with_defaults(rows: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: rows.get(key, DEFAULTS[key]) for key in keys}


def read(session: Session, *keys: str) -> dict[str, Any]:
    found = session.exec(select(ServerSetting).where(col(ServerSetting.key).in_(keys)))
    return _with_defaults({s.key: s.value for s in found}, keys)


async def aread(session: AsyncSession, *keys: str) -> dict[str, Any]:
    found = await session.exec(select(ServerSetting).where(col(ServerSetting.key).in_(keys)))
    return _with_defaults({s.key: s.value for s in found}, keys)


async def write(session: AsyncSession, by: uuid.UUID, values: dict[str, Any]) -> None:
    for key, value in values.items():
        if key not in DEFAULTS:
            raise KeyError(key)
        row = {"key": key, "value": value, "updated_by": by}
        await session.exec(
            insert(ServerSetting)
            .values(**row)
            .on_conflict_do_update(
                index_elements=["key"],
                set_={"value": value, "updated_by": by, "updated_at": func.now()},
            )
        )
    await session.commit()
