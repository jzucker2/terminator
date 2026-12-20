"""Server-wide switches superusers change at runtime (the server_settings table). Sync reads
for jobs, async reads and writes for the API and GUI. A key without a row has its default
from DEFAULTS, so a new switch needs no migration.
"""

import uuid
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, delete, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import ServerSetting

WEATHER = "weather_enabled"  # NWS lookups for everyone (users still opt in)
AIR_QUALITY = "air_quality_enabled"  # AirNow lookups for everyone (likewise)
OPEN_METEO = "open_meteo_enabled"  # Open-Meteo's weather and air quality for everyone (likewise)
WEBHOOKS = "webhooks_enabled"  # outbound webhook deliveries for everyone (users add their own)
PUSH = "push_enabled"  # push notifications to the phone app for everyone (users opt in)
# Activities a night to get full details for, for everyone (0: off). See followups.trickle.
DETAILS_PER_NIGHT = "details_per_night"
# The phone app's features, for everyone (GET /client-config; services/client_config.py).
APP_HEALTH_SYNC = "app_health_sync"
APP_BACKGROUND_REFRESH = "app_background_refresh"
APP_NOTIFICATION_ACTIONS = "app_notification_actions"
APP_VERBOSE_LOGGING = "app_verbose_logging"
# Who may sign up (open, invite or closed; users.signups). Unset: the SIGNUPS setting.
SIGNUPS = "signups"
DEFAULTS: dict[str, Any] = {
    WEATHER: True,
    AIR_QUALITY: True,
    OPEN_METEO: True,
    WEBHOOKS: True,
    PUSH: True,
    DETAILS_PER_NIGHT: 0,
    APP_HEALTH_SYNC: True,
    APP_BACKGROUND_REFRESH: True,
    APP_NOTIFICATION_ACTIONS: True,
    APP_VERBOSE_LOGGING: False,
    SIGNUPS: None,
}
# What each does, for Admin > Settings (a test checks every key has one). They're changed on
# Admin > Users and invites.
DESCRIPTIONS: dict[str, str] = {
    WEATHER: "Weather lookups (NWS) for everyone; users still turn them on for themselves.",
    AIR_QUALITY: "Air quality lookups (AirNow) for everyone; users still turn them on for "
    "themselves.",
    OPEN_METEO: "Weather and air quality lookups from Open-Meteo for everyone; users still "
    "turn them on for themselves.",
    WEBHOOKS: "Outbound webhook deliveries for everyone.",
    PUSH: "Push notifications to the phone app for everyone; users still turn them on for "
    "themselves.",
    DETAILS_PER_NIGHT: "Activities a night to get full details for, for everyone (0: off).",
    APP_HEALTH_SYNC: "The phone app sends Apple Health data, for everyone (a phone's Developer "
    "settings can override it).",
    APP_BACKGROUND_REFRESH: "The phone app refreshes in the background, for everyone (a phone's "
    "Developer settings can override it).",
    APP_NOTIFICATION_ACTIONS: "The phone app offers actions on notifications, such as renaming, "
    "for everyone (a phone's Developer settings can override it).",
    APP_VERBOSE_LOGGING: "The phone app logs in detail, for bug reports, for everyone (a phone's "
    "Developer settings can override it).",
    SIGNUPS: "Who may sign up: open (anyone), invite (with a code from Admin) or closed. Unset, "
    "the SIGNUPS setting decides.",
}


def details_per_night(session: Session) -> int:
    value: int = read(session, DETAILS_PER_NIGHT)[DETAILS_PER_NIGHT]
    return value


async def adetails_per_night(session: AsyncSession) -> int:
    value: int = (await aread(session, DETAILS_PER_NIGHT))[DETAILS_PER_NIGHT]
    return value


def _with_defaults(rows: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: rows.get(key, DEFAULTS[key]) for key in keys}


def read(session: Session, *keys: str) -> dict[str, Any]:
    found = session.exec(select(ServerSetting).where(col(ServerSetting.key).in_(keys)))
    return _with_defaults({s.key: s.value for s in found}, keys)


async def aread(session: AsyncSession, *keys: str) -> dict[str, Any]:
    found = await session.exec(select(ServerSetting).where(col(ServerSetting.key).in_(keys)))
    return _with_defaults({s.key: s.value for s in found}, keys)


def _upsert(key: str, value: Any, by: uuid.UUID | None) -> Any:
    if key not in DEFAULTS:
        raise KeyError(key)
    return (
        insert(ServerSetting)
        .values(key=key, value=value, updated_by=by)
        .on_conflict_do_update(
            index_elements=["key"],
            set_={"value": value, "updated_by": by, "updated_at": func.now()},
        )
    )


async def write(session: AsyncSession, by: uuid.UUID, values: dict[str, Any]) -> None:
    for key, value in values.items():
        await session.exec(_upsert(key, value, by))
    await session.commit()


def write_sync(session: Session, by: uuid.UUID | None, values: dict[str, Any]) -> None:
    """`write` for the command line (`by` is None: no account changed it)."""
    for key, value in values.items():
        session.exec(_upsert(key, value, by))
    session.commit()


async def clear(session: AsyncSession, key: str) -> None:
    """Back to the default: the row goes."""
    await session.exec(delete(ServerSetting).where(col(ServerSetting.key) == key))
    await session.commit()


def clear_sync(session: Session, key: str) -> None:
    session.exec(delete(ServerSetting).where(col(ServerSetting.key) == key))
    session.commit()
