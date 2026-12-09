"""Superusers manage accounts and invites."""

import uuid

from fastapi import APIRouter, HTTPException, Request, Response, status

from app.api.deps import SessionDep, SuperUser
from app.core import auth_events
from app.models import User
from app.models.invite import InviteCreate, InviteCreated, InvitePublic
from app.models.server_setting import ConditionsSwitches, ConditionsSwitchesUpdate
from app.models.user import AdminUser, AdminUserUpdate
from app.services import conditions, users

router = APIRouter(prefix="/admin", tags=["admin"])


async def _user(session: SessionDep, user_id: uuid.UUID) -> User:
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return target


@router.get("/users")
async def list_users(session: SessionDep, admin: SuperUser) -> list[AdminUser]:
    """Every account, oldest first, with its Strava link and activity count."""
    return await users.list_users(session)


@router.patch("/users/{user_id}")
async def update_user(
    user_id: uuid.UUID, body: AdminUserUpdate, session: SessionDep, admin: SuperUser
) -> AdminUser:
    """Activate or deactivate an account. Deactivated accounts can't log in, and their
    current logins stop working; their data is kept. Not your own. Superuser rights aren't
    changed here: only the CLI grants them (`make superuser`)."""
    target = await _user(session, user_id)
    try:
        await users.set_active(session, admin, target, body.is_active)
    except users.AdminError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None
    return next(u for u in await users.list_users(session) if u.id == user_id)


@router.post("/users/{user_id}/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_user(
    user_id: uuid.UUID, request: Request, session: SessionDep, admin: SuperUser
) -> Response:
    """End every login the user has (tokens and web sessions)."""
    await users.log_out_everywhere(session, await _user(session, user_id))
    auth_events.logout_everywhere(request, "admin")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/invites", status_code=status.HTTP_201_CREATED)
async def create_invite(body: InviteCreate, session: SessionDep, admin: SuperUser) -> InviteCreated:
    """A one-time sign-up code (for SIGNUPS=invite). The response is the only time the
    code is shown."""
    invite, code = await users.create_invite(session, admin, body.note, body.expires_in_days)
    return InviteCreated.model_validate(invite, update={"code": code})


@router.get("/invites")
async def list_invites(session: SessionDep, admin: SuperUser) -> list[InvitePublic]:
    """Newest first, used or not."""
    return await users.list_invites(session)


@router.delete("/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_invite(invite_id: uuid.UUID, session: SessionDep, admin: SuperUser) -> None:
    """Withdraw an invite (an unused code stops working)."""
    if not await users.delete_invite(session, invite_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invite not found")


@router.get("/conditions")
async def get_conditions_switches(session: SessionDep, admin: SuperUser) -> ConditionsSwitches:
    """Weather (NWS) and air quality (AirNow) lookups for everyone. A source is `on` when the
    server set it up (`configured`: NWS_USER_AGENT / AIRNOW_API_KEY) and no superuser turned
    it off (`enabled`, on by default). Users still turn each on for themselves."""
    return await conditions.aswitches(session)


@router.patch("/conditions")
async def set_conditions_switches(
    body: ConditionsSwitchesUpdate, session: SessionDep, admin: SuperUser
) -> ConditionsSwitches:
    """Turn weather or air quality lookups off (or back on) for everyone, e.g. while a source
    isn't working. Fields left out stay as they are. Jobs already queued check again when they
    run, so they skip too."""
    return await conditions.set_switches(session, admin.id, body.weather, body.air_quality)
