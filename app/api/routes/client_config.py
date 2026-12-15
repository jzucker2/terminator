"""What the phone app reads at launch: its configuration from the server."""

from fastapi import APIRouter

from app.api.deps import CurrentUser, SessionDep
from app.models.server_setting import ClientConfig
from app.services import client_config

router = APIRouter(tags=["devices"])


@router.get("/client-config")
async def get_client_config(session: SessionDep, user: CurrentUser) -> ClientConfig:
    """The phone app's configuration, read at launch: `features`, each on or off for everyone
    (superusers change them on Admin), so a feature can be turned off without a release. A
    phone's own Developer settings can still override them. More may be added: ignore what
    you don't know."""
    return await client_config.config(session)
