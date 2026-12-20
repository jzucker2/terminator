"""What the phone app reads at launch: its configuration from the server."""

from fastapi import APIRouter, Request

from app.api.deps import CurrentUser, SessionDep
from app.models.server_setting import ClientConfig
from app.services import client_config

router = APIRouter(tags=["devices"])


@router.get("/client-config")
async def get_client_config(
    request: Request, session: SessionDep, user: CurrentUser
) -> ClientConfig:
    """The phone app's configuration, read at launch: `features`, each on or off for everyone
    (superusers change them on Admin), so a feature can be turned off without a release. A
    phone's own Developer settings can still override them. `web_app`: whether this server
    has its web app (`WEB_ENABLED`); without it, links to its pages ("Open on the server")
    answer 404. `conditions`: which weather and air quality sources it offers (`weather`:
    NWS, `air_quality`: AirNow, `open_meteo`), each `configured`, `enabled` (not turned off by
    a superuser) and `on` (both), with `days_back`, how far "Look up missing" reaches. More
    may be added: ignore what you don't know."""
    return await client_config.config(session, request.app.state.web_app)
