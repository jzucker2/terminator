"""Activities already stored in Postgres. These endpoints never call Strava."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, SessionDep
from app.models import StravaActivity
from app.models.strava import (
    ActivityCount,
    ActivityDetail,
    ActivityPage,
    ActivityRename,
    ActivityTotals,
    Period,
)
from app.models.user import WeekStart
from app.services import activities, strava
from app.services.activities import ActivityFilters

router = APIRouter(prefix="/activities", tags=["activities"])


def activity_filters(
    sport_type: Annotated[
        list[str] | None,
        Query(
            description="Repeat for several, e.g. sport_type=Run&sport_type=TrailRun. "
            '"unknown" matches activities with no sport type.'
        ),
    ] = None,
    gear_id: Annotated[
        list[str] | None,
        Query(
            description='Strava gear id, e.g. g28416614. Repeat for several. "none" matches '
            "activities with no gear."
        ),
    ] = None,
    after: Annotated[
        datetime | None,
        Query(description="Start time at or after this (ISO 8601; server TIMEZONE if no offset)"),
    ] = None,
    before: Annotated[
        datetime | None,
        Query(description="Start time before this (ISO 8601; server TIMEZONE if no offset)"),
    ] = None,
    commute: bool | None = None,
    trainer: Annotated[bool | None, Query(description="Indoor / trainer activities")] = None,
    manual: Annotated[bool | None, Query(description="Entered by hand, not recorded")] = None,
    private: bool | None = None,
) -> ActivityFilters:
    """Query filters shared by the list, count and totals endpoints."""
    return ActivityFilters(
        sport_types=tuple(sport_type or ()),
        gear_ids=tuple(gear_id or ()),
        after=after,
        before=before,
        commute=commute,
        trainer=trainer,
        manual=manual,
        private=private,
    )


FiltersDep = Annotated[ActivityFilters, Depends(activity_filters)]


@router.get("")
async def list_activities(
    session: SessionDep,
    user: CurrentUser,
    filters: FiltersDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ActivityPage:
    """Your synced activities, newest first. Reads the local database only."""
    return await activities.list_activities(
        session, user.id, limit=limit, offset=offset, filters=filters
    )


# /count and /totals are declared before /{activity_id}, which would otherwise try to parse
# them as ids.
@router.get("/count")
async def count_activities(
    session: SessionDep, user: CurrentUser, filters: FiltersDep
) -> ActivityCount:
    """How many synced activities match the filters, in total and per sport type."""
    return await activities.count_activities(session, user.id, filters)


@router.get("/totals")
async def activity_totals(
    session: SessionDep,
    user: CurrentUser,
    filters: FiltersDep,
    period: Period = Period.month,
    by_sport: Annotated[bool, Query(description="One bucket per period and sport")] = False,
    week_start: Annotated[
        WeekStart | None, Query(description="First day of a week; default: your preference")
    ] = None,
) -> ActivityTotals:
    """Count, distance, time and elevation per week, month or year, oldest first.

    Periods follow the server TIMEZONE. Weeks start on your preference (Monday unless you
    chose Sunday in the GUI's settings), or on `week_start`. Empty periods are left out.
    """
    return await activities.activity_totals(
        session,
        user.id,
        period,
        by_sport=by_sport,
        filters=filters,
        week_start=week_start or user.week_start,
    )


@router.get("/{activity_id}", response_model=ActivityDetail)
async def get_activity(
    activity_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> StravaActivity:
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    return activity


@router.post("/{activity_id}/rename", response_model=ActivityDetail)
async def rename_activity(
    activity_id: uuid.UUID, body: ActivityRename, session: SessionDep, user: CurrentUser
) -> StravaActivity:
    """Rename an activity, on Strava and here (`strava: true`, the default) or here only.

    On Strava it also adds `Updated by terminator v<version>` to the end of the description
    (replacing an earlier such line), and needs the `activity:write` permission: link again
    with it (`GET /strava/connect?write=true`), or you get 403. If Strava refuses, nothing
    changes here. A rename here only is kept in `local_name`, which syncs never change;
    renaming on Strava (or giving Strava's own name back) clears it.
    """
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    name = strava.tidy_name(body.name)
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The name is blank")
    if not body.strava:
        await activities.rename_locally(session, activity, name)
    else:
        strava_id = activity.strava_id
        try:
            await run_in_threadpool(strava.rename_activity_now, user.id, strava_id, name)
        except strava.EditError as error:
            code, detail = strava.EDIT_ERROR_STATUS[error.code]
            raise HTTPException(code, detail) from None
    await session.refresh(activity)
    return activity
