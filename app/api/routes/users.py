from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser, SessionDep
from app.models import User
from app.models.user import NamePresets, NamePresetsUpdate, Preferences, UserPublic
from app.services import presets, users

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserPublic)
async def read_me(user: CurrentUser) -> User:
    return user


@router.patch("/me/preferences", response_model=UserPublic)
async def update_preferences(body: Preferences, session: SessionDep, user: CurrentUser) -> User:
    """Change your display preferences: `week_start` (weekly totals, here and in the GUI),
    `units` (how the GUI shows distances), `time_format`, and `activity_columns` (the GUI's
    activity list columns, in order; `[]` restores the defaults). Omitted fields stay as they
    are. The API always
    returns SI units (metres, seconds, m/s) whatever `units` says."""
    await users.set_preferences(session, user, body)
    return user


@router.get("/me/name-presets")
async def read_name_presets(user: CurrentUser) -> NamePresets:
    """Your quick names for renaming activities, by Strava sport type (e.g. "Workout").
    `defaults` is true until you change them."""
    return presets.state(user)


@router.put("/me/name-presets/{sport_type}")
async def set_name_presets(
    sport_type: str, body: NamePresetsUpdate, session: SessionDep, user: CurrentUser
) -> NamePresets:
    """Replace one sport type's names, in order. An empty list removes the sport type.
    At most 30 names per sport type, 255 characters each, and 50 sport types."""
    try:
        await presets.set_for_sport(session, user, sport_type, body.names)
    except presets.PresetError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from None
    return presets.state(user)


@router.delete("/me/name-presets/{sport_type}")
async def delete_name_presets(
    sport_type: str, session: SessionDep, user: CurrentUser
) -> NamePresets:
    """Remove one sport type's names."""
    try:
        await presets.set_for_sport(session, user, sport_type, [])
    except presets.PresetError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from None
    return presets.state(user)


@router.delete("/me/name-presets")
async def reset_name_presets(session: SessionDep, user: CurrentUser) -> NamePresets:
    """Go back to the defaults."""
    await presets.reset(session, user)
    return presets.state(user)
