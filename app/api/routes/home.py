from fastapi import APIRouter

from app.api.deps import CurrentUser, SessionDep, TimeZoneDep
from app.models.home import HomeSummary
from app.services import home

router = APIRouter(prefix="/home", tags=["home"])


@router.get("")
async def read_home(session: SessionDep, user: CurrentUser, tz: TimeZoneDep) -> HomeSummary:
    """The phone app's Home tab in one request: today's steps (and the goal, and the week's),
    this week's totals (all together and per sport type, with the Garmin devices to name) and
    its activities, what needs doing (activities from the last 7 days still missing something,
    as each one's `missing` says), the linked Strava account and when the server last heard
    from it, your current injuries, and the workout rotation when it's shown on Home.

    Weeks start on your week start (`week_start`). Today, this week and the rotation's
    yesterday, today and tomorrow are in `tz`, so they match the phone's calendar; without it,
    in your time zone (`time_zone` in PATCH /users/me/preferences), or the server's TIMEZONE if
    you haven't set one. 422 for a time zone the server doesn't know."""
    return await home.summary(session, user, tz)
