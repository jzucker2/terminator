import structlog
from fastapi import APIRouter, HTTPException, Request, Response, status
from starlette.concurrency import run_in_threadpool

from app.api.deps import (
    CREDENTIALS_ERROR,
    CurrentLogin,
    CurrentUser,
    RedisDep,
    SessionDep,
    client_ip,
)
from app.api.routes.auth import _tokens, too_many
from app.models import User
from app.models.user import (
    AccountDeletion,
    NamePresets,
    NamePresetsUpdate,
    PasswordChange,
    Preferences,
    TokenPair,
    UserPublic,
)
from app.services import presets, rate_limit, users

router = APIRouter(prefix="/users", tags=["users"])
log = structlog.get_logger(__name__)


@router.get("/me", response_model=UserPublic)
async def read_me(user: CurrentUser) -> User:
    return user


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
async def delete_me(
    body: AccountDeletion, request: Request, redis: RedisDep, user: CurrentUser
) -> Response:
    """Delete your account and everything of yours, for good: revokes our access at Strava,
    then deletes your activities, gear, weather and air quality, devices, webhooks, API keys
    and settings. Takes your password (`403` if it's wrong; wrong ones count against the login
    limits, so `429` after too many). A `204` means it's all deleted; a `502` means Strava
    couldn't be reached and nothing was deleted: try again."""
    try:
        right = await run_in_threadpool(
            rate_limit.password_again,
            redis,
            user.email,
            user.hashed_password,
            body.password,
            client_ip(request),
        )
    except rate_limit.TooManyFailuresError as error:
        raise too_many(error.wait, "wrong passwords") from None
    if not right:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Wrong password")
    try:
        await users.delete_account(user)
    except users.StravaRevokeError:
        log.warning("users.delete_failed", user_id=str(user.id), exc_info=True)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Could not revoke access at Strava; nothing was deleted"
        ) from None
    log.info("users.deleted", user_id=str(user.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/me/password")
async def change_password(
    body: PasswordChange,
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    login: CurrentLogin,
) -> TokenPair:
    """Change your password. Takes the current one too (`403` if it's wrong; wrong ones count
    against the login limits, so `429` after too many); the new one is 8 to 128 characters.
    Every login you have ends, as with `POST /auth/logout-all` (other phones' devices are
    removed), except this one: the answer is new tokens for it, and a phone keeps its device.
    The tokens you sent stop working. `401` if this login ended meanwhile (logged out
    everywhere, its phone removed, or the password changed elsewhere), and nothing changes: of
    two changes at once, only the first goes through."""
    user = login.user
    checked_hash = user.hashed_password  # what the current password is checked against
    try:
        right = await run_in_threadpool(
            rate_limit.password_again,
            redis,
            user.email,
            user.hashed_password,
            body.current_password,
            client_ip(request),
        )
    except rate_limit.TooManyFailuresError as error:
        raise too_many(error.wait, "wrong passwords") from None
    if not right:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Wrong password")
    device = login.device.id if login.device else None
    try:
        await users.change_password(
            session, user, body.new_password, checked_hash=checked_hash, keep_device=device
        )
    except users.PasswordNotChanged as refused:
        if refused.reason == "ended":
            raise CREDENTIALS_ERROR from None
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Wrong password") from None
    log.info("users.password_changed", user_id=str(user.id), device=device is not None)
    return _tokens(user, device)


@router.patch("/me/preferences", response_model=UserPublic)
async def update_preferences(body: Preferences, session: SessionDep, user: CurrentUser) -> User:
    """Change your display preferences: `week_start` (weekly totals, here and in the GUI),
    `units` (how the GUI shows distances), `time_format`, `time_zone` (yours, for today, this
    week and the days things fell on; `""` for the server's), and `activity_columns` (the GUI's
    activity list columns, in order; `[]` restores the defaults). Omitted fields stay as they
    are. 422 for a time zone the server doesn't know. The API always returns SI units (metres,
    seconds, m/s) whatever `units` says."""
    try:
        await users.set_preferences(session, user, body)
    except users.UnknownTimeZoneError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The database doesn't know that time zone"
        ) from None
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
