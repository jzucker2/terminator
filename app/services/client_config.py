"""The phone app's configuration from the server (GET /client-config): its features, on or
off for everyone, kept as server settings so superusers change them at runtime (Admin), and
whether the server has its web app (`web_app`, from WEB_ENABLED)."""

import uuid

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.server_setting import ClientConfig, ClientFeatures
from app.services import conditions, server_settings

# Each feature (ClientFeatures' fields, as the app knows them) and its server setting.
FEATURES: dict[str, str] = {
    "health_sync": server_settings.APP_HEALTH_SYNC,
    "background_refresh": server_settings.APP_BACKGROUND_REFRESH,
    "notification_actions": server_settings.APP_NOTIFICATION_ACTIONS,
    "verbose_logging": server_settings.APP_VERBOSE_LOGGING,
}


async def features(session: AsyncSession) -> ClientFeatures:
    values = await server_settings.aread(session, *FEATURES.values())
    return ClientFeatures(**{name: bool(values[key]) for name, key in FEATURES.items()})


async def config(session: AsyncSession, web_app: bool) -> ClientConfig:
    """`web_app`: whether this server has its web app (the app's `WEB_ENABLED`)."""
    return ClientConfig(
        features=await features(session),
        web_app=web_app,
        conditions=await conditions.offered(session),
    )


async def set_features(
    session: AsyncSession, by: uuid.UUID, changes: dict[str, bool | None]
) -> ClientFeatures:
    """Change the features named in `changes` (None leaves one as it is)."""
    values = {FEATURES[name]: on for name, on in changes.items() if on is not None}
    if values:
        await server_settings.write(session, by, values)
    return await features(session)
