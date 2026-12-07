"""Activities already stored in Postgres. These endpoints never call Strava."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import CurrentUser, SessionDep
from app.models import Activity
from app.models.strava import ActivityDetail, ActivityPage
from app.services import activities
from app.services.activities import ActivityFilters

router = APIRouter(prefix="/activities", tags=["activities"])


@router.get("")
async def list_activities(
    session: SessionDep,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sport_type: str | None = None,
    after: Annotated[
        datetime | None,
        Query(description="Start time at or after this (ISO 8601; server TIMEZONE if no offset)"),
    ] = None,
    before: Annotated[
        datetime | None,
        Query(description="Start time before this (ISO 8601; server TIMEZONE if no offset)"),
    ] = None,
) -> ActivityPage:
    """Your synced activities, newest first. Reads the local database only."""
    filters = ActivityFilters(sport_type=sport_type, after=after, before=before)
    return await activities.list_activities(
        session, user.id, limit=limit, offset=offset, filters=filters
    )


@router.get("/{activity_id}", response_model=ActivityDetail)
async def get_activity(activity_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> Activity:
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    return activity
