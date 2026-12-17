"""The web app's words and icons, for the phone app (services/labels.py)."""

from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.models.labels import Labels
from app.services import labels as labels_service

router = APIRouter(tags=["devices"])


@router.get("/labels")
async def get_labels(user: CurrentUser) -> Labels:
    """The web app's words and icons, so the phone app can use the same: each sport type with
    an icon of its own (`sport_type`, `label`, `icon`; any other gets `generic_icon` and its
    name spaced, "WeightTraining" as "Weight Training"), gear kinds, the default name presets'
    icons, and each kind of notification (`category`, as in a payload's `aps.category`, its
    `label`, the same words as Settings, and the `preference` that turns it on or off). Icons
    are names of symbols in the web app's `static/icons.svg`. The same for everyone; more may
    be added: ignore what you don't know. Measurement kinds are `GET /apple-health/kinds` and
    `GET /apple-health/daily/kinds`."""
    return labels_service.labels()
