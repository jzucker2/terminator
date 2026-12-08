"""Strava gear (shoes, bikes) stored in Postgres. These endpoints never call Strava."""

from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser, SessionDep
from app.models.strava import GearKind, GearPublic
from app.services import gear

router = APIRouter(prefix="/gear", tags=["gear"])


@router.get("")
async def list_gear(
    session: SessionDep, user: CurrentUser, kind: GearKind | None = None
) -> list[GearPublic]:
    """Your gear, most recently used first, with usage from your synced activities.

    `distance_m` is Strava's total for the gear (it includes distance added by hand in
    Strava); `activity_distance_m` sums the synced activities that use it.
    """
    return await gear.list_gear(session, user.id, kind)


@router.get("/{gear_id}")
async def get_gear(gear_id: str, session: SessionDep, user: CurrentUser) -> GearPublic:
    """One item of gear by its Strava id, e.g. g28416614."""
    item = await gear.get_gear(session, user.id, gear_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    return item
