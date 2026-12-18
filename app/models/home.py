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


class HomeWeek(SQLModel):
    """One week's activities, all together and per sport type (most activities first)."""

    week_start: date  # its first day, on the user's week start
    week_end: date  # its last day
    total: ActivitySums
    by_sport: list[HomeSport]  # only sport types with activities that week


class HomeSummary(SQLModel):
    """Today and this week at a glance, what needs doing, and how fresh it is."""

    timezone: str  # the time zone the days and weeks below are in (`tz`, yours, or the server's)
    today: date
    week_start: date  # this week's first day, on the user's week start
    week_end: date  # its last day
    steps: HomeSteps
    total: ActivitySums  # this week's activities, all together
    by_sport: list[HomeSport]  # each sport type's, most activities first
    # The last RECENT_WEEKS weeks, oldest first, ending with this one (the same as `total` and
    # `by_sport`), each whole and weeks without activities included: this week against last is
    # the last two. GET /labels' sport_groups says which sport types the web app adds up.
    recent_weeks: list[HomeWeek]
    # The Garmin devices that recorded any of recent_weeks' activities, to name beside
    # comparisons and charts built from them, as garmin_devices is for this week's.
    recent_garmin_devices: list[str]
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
