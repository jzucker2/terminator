"""GET /home: the phone app's Home tab in one request."""

from datetime import date

from sqlmodel import SQLModel

from app.models.injury import InjuryPublic
from app.models.rotation import RotationStatus
from app.models.strava import ActivityPublic, ActivitySums, StravaAccountPublic


class HomeSteps(SQLModel):
    day: date  # today, in the time zone asked for
    steps: int | None  # today's steps from Apple Health; null until the phone sends them
    goal: int | None  # the daily step goal; null: none
    week: int  # this week's steps so far (days with none count 0)


class HomeSport(ActivitySums):
    sport_type: str  # "unknown" for activities without one


class HomeSummary(SQLModel):
    """Today and this week at a glance, what needs doing, and how fresh it is."""

    timezone: str  # the time zone the days and weeks below are in (`tz`, yours, or the server's)
    today: date
    week_start: date  # this week's first day, on the user's week start
    week_end: date  # its last day
    steps: HomeSteps
    total: ActivitySums  # this week's activities, all together
    by_sport: list[HomeSport]  # each sport type's, most activities first
    # The Garmin devices that recorded any of this week's activities ("Garmin Forerunner
    # 265"): Garmin asks totals built from its devices' data to name them. Empty if none.
    garmin_devices: list[str]
    # This week's activities, newest first (at most 100), each with what it's `missing`.
    activities: list[ActivityPublic]
    # Activities from the last NEEDS_DOING_DAYS days still missing something, newest first
    # (at most 50): Home's "Needs doing".
    needs_doing: list[ActivityPublic]
    # The linked Strava account and when the server last heard from it; null if none is linked.
    strava: StravaAccountPublic | None
    current_injuries: list[InjuryPublic]  # injuries not over yet
    # The workout rotation, when one is set up and shown on Home; null otherwise.
    rotation: RotationStatus | None
