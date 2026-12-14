"""Strava gear (shoes, bikes) stored in Postgres. These endpoints never call Strava
themselves: a refresh queues gear jobs that do."""

from fastapi import APIRouter, HTTPException, status
from sqlmodel import select

from app.api.deps import CurrentUser, QueueDep, SessionDep
from app.models import StravaAccount
from app.models.strava import (
    GearBulkResult,
    GearBulkUpdate,
    GearDefaults,
    GearKind,
    GearPublic,
    GearRefresh,
    GearUpdate,
)
from app.services import gear
from app.services.gear import GearFilters

router = APIRouter(prefix="/gear", tags=["gear"])


@router.get("")
async def list_gear(
    session: SessionDep,
    user: CurrentUser,
    kind: GearKind | None = None,
    active: bool | None = None,
    running: bool | None = None,
    default: bool | None = None,
) -> list[GearPublic]:
    """Your gear, most recently used first, with usage from your synced activities.

    `distance_m` is Strava's total for the gear (it includes distance added by hand in
    Strava); `activity_distance_m` sums the synced activities that use it.

    Every bike and pair of shoes on your Strava profile is here after a sync, used or not.
    Filter with `active`, `running` and `default` (true or false):

    - `active`: your `is_active` if set, otherwise active unless Strava says it's retired.
    - `running`: your `is_running` if set, otherwise true for shoes.
    - `default`: the default of its kind here: your local default if you set one of that
      kind (`local_default`), otherwise Strava's default (`primary`).
    """
    filters = GearFilters(kind=kind, active=active, running=running, default=default)
    return await gear.list_gear(session, user.id, filters)


@router.get("/default")
async def default_gear(session: SessionDep, user: CurrentUser) -> GearDefaults:
    """Your default bike and shoes: the local default of each kind if you set one,
    otherwise Strava's default (`primary`). Strava's API can't change Strava's default, so a
    local default applies in this app only."""
    return await gear.defaults(session, user.id)


@router.patch("")
async def update_many(
    body: GearBulkUpdate, session: SessionDep, user: CurrentUser
) -> GearBulkResult:
    """Set `is_active` and/or `is_running` on several items of gear at once, such as marking
    a pile of old shoes not active. Null resets a field to follow Strava (or the guess)."""
    return GearBulkResult(updated=await gear.update_many(session, user.id, body))


@router.get("/{gear_id}")
async def get_gear(gear_id: str, session: SessionDep, user: CurrentUser) -> GearPublic:
    """One item of gear by its Strava id, e.g. g28416614."""
    item = await gear.get_gear(session, user.id, gear_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    return item


@router.patch("/{gear_id}")
async def update_gear(
    gear_id: str, body: GearUpdate, session: SessionDep, user: CurrentUser
) -> GearPublic:
    """Change your own fields on one item of gear; these stay here and syncs never change
    them. Omitted fields stay as they are.

    - `is_active`: false hides it from the GUI's edit dialog (null: follow Strava).
    - `is_running`: whether it's for runs (null: shoes are, the rest aren't).
    - `local_default`: true makes it the default of its kind here, replacing any other
      local default of that kind; false clears it. Strava's own default doesn't change.
    """
    item = await gear.update_gear(session, user.id, gear_id, body)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    return item


async def _linked(session: SessionDep, user: CurrentUser) -> None:
    found = await session.exec(select(StravaAccount.id).where(StravaAccount.user_id == user.id))
    if found.first() is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Link your Strava account first.")


@router.post("/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_gear(session: SessionDep, user: CurrentUser, queue: QueueDep) -> GearRefresh:
    """Fetch all your gear from Strava again (its distance, name, retired, ...), now rather
    than at the next sync: a gear job per bike or pair of shoes, one Strava call each (see
    GET /jobs, kind `gear`). Gear with a job pending already isn't asked for twice. 409 if
    Strava isn't linked."""
    await _linked(session, user)
    result = await gear.queue_refresh(session, queue, user.id)
    assert result is not None  # only None for one gear id that isn't yours
    return result


@router.post("/{gear_id}/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_one_gear(
    gear_id: str, session: SessionDep, user: CurrentUser, queue: QueueDep
) -> GearRefresh:
    """Fetch one item of gear from Strava again, in a gear job. 404 if it isn't yours (or
    Strava no longer has it), 409 if Strava isn't linked."""
    await _linked(session, user)
    result = await gear.queue_refresh(session, queue, user.id, gear_id)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    return result
