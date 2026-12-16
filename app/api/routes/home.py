from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import CurrentUser, SessionDep
from app.models.home import HomeSummary
from app.services import home

router = APIRouter(prefix="/home", tags=["home"])


@router.get("")
async def read_home(
    session: SessionDep,
    user: CurrentUser,
    tz: Annotated[
        str | None,
        Query(
            max_length=64,
            description="Your time zone (IANA, e.g. America/New_York), for today and this "
            "week; the server's TIMEZONE without it.",
        ),
    ] = None,
) -> HomeSummary:
    """The phone app's Home tab in one request: today's steps (and the goal, and the week's),
    this week's totals (all together and per sport type, with the Garmin devices to name) and
    its activities, what needs doing (activities from the last 7 days still missing something,
    as each one's `missing` says), the linked Strava account and when the server last heard
    from it, your current injuries, and the workout rotation when it's shown on Home.

    Weeks start on your week start (`week_start`). Today and this week are in `tz`, so they
    match the phone's calendar; 422 for a time zone the server doesn't know."""
    zone = None
    if tz:
        try:
            zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown time zone"
            ) from None
    return await home.summary(session, user, zone)
