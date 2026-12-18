"""The phone app's Home tab in one request (GET /home), from the services the web app's home
page and the other endpoints use: nothing here that they don't already work out."""

from datetime import date, datetime, time, timedelta, tzinfo

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.core.config import get_settings
from app.models import StravaAccount
from app.models.home import HomeSport, HomeSteps, HomeSummary, HomeWeek
from app.models.strava import ActivitySums, Period, StravaAccountPublic
from app.models.user import User, WeekStart
from app.services import activities, apple_health, injuries, labels, presets, push, rotation
from app.services.activities import ActivityFilters

# How far back "Needs doing" looks, as the app's Home does: older activities aren't asked about.
NEEDS_DOING_DAYS = 7
WEEK_MAX = 100  # activities listed for the week (the totals count them all)
NEEDS_DOING_MAX = 50
RECENT_WEEKS = 8  # weeks to compare, ending with the one shown


def _sums(parts: list[HomeSport]) -> ActivitySums:
    return ActivitySums(
        count=sum(b.count for b in parts),
        distance_m=sum(b.distance_m for b in parts),
        moving_time_s=sum(b.moving_time_s for b in parts),
        elapsed_time_s=sum(b.elapsed_time_s for b in parts),
        total_elevation_gain_m=sum(b.total_elevation_gain_m for b in parts),
    )


def _window(start: date, zone: tzinfo, weeks: int = RECENT_WEEKS) -> ActivityFilters:
    """The `weeks` weeks ending with the one starting on `start`, in `zone`."""
    first = start - timedelta(weeks=weeks - 1)
    end = start + timedelta(weeks=1)
    return ActivityFilters(
        after=datetime.combine(first, time(), zone), before=datetime.combine(end, time(), zone)
    )


async def recent_garmin_devices(
    session: AsyncSession, user: User, start: date, zone: tzinfo, weeks: int = RECENT_WEEKS
) -> list[str]:
    """The Garmin devices that recorded any of recent_weeks' activities, to name beside
    anything built from them (Garmin's attribution)."""
    where = activities.conditions(user.id, _window(start, zone, weeks))
    return await activities.garmin_devices(session, user.id, where)


async def recent_weeks(
    session: AsyncSession, user: User, start: date, zone: tzinfo, weeks: int = RECENT_WEEKS
) -> list[HomeWeek]:
    """The `weeks` weeks ending with the one starting on `start`, oldest first, each one's
    total and sums per sport type (most activities first); weeks without any are there too,
    as zeros. In `zone`, with weeks on the user's week start."""
    first = start - timedelta(weeks=weeks - 1)
    window = _window(start, zone, weeks)
    totals = await activities.activity_totals(
        session,
        user.id,
        Period.week,
        by_sport=True,
        filters=window,
        week_start=user.week_start,
        tz=zone,
    )
    by_week: dict[date, list[HomeSport]] = {}
    for b in totals.buckets:
        by_week.setdefault(b.start, []).append(
            HomeSport(
                **b.model_dump(include=set(ActivitySums.model_fields)),
                sport_type=b.sport_type or activities.UNKNOWN_SPORT,
            )
        )
    found = []
    for i in range(weeks):
        day = first + timedelta(weeks=i)
        sports = sorted(
            by_week.get(day, []), key=lambda s: (-s.count, -s.moving_time_s, s.sport_type)
        )  # as sums_by_sport orders them
        found.append(
            HomeWeek(
                week_start=day,
                week_end=day + timedelta(days=6),
                total=_sums(sports),
                by_sport=sports,
            )
        )
    return found


def by_group(week: HomeWeek) -> dict[str, ActivitySums]:
    """A week's sums per sport group (labels.SPORT_GROUPS, runs together) or sport type, most
    activities first."""
    parts: dict[str, list[HomeSport]] = {}
    for s in week.by_sport:
        parts.setdefault(labels.group_of(s.sport_type), []).append(s)
    sums = {name: _sums(p) for name, p in parts.items()}
    return dict(sorted(sums.items(), key=lambda item: (-item[1].count, item[0])))


async def summary(session: AsyncSession, user: User, tz: tzinfo | None = None) -> HomeSummary:
    """Home for `user`, with today and this week in `tz` (the phone's), or without it in the
    user's time zone (or the server's TIMEZONE), as the web app's home page has them."""
    zone = tz or server_time.zone(user.time_zone)
    now = server_time.now().astimezone(zone)
    today = now.date()
    start = server_time.week_start(today, WeekStart(user.week_start).weekday)
    end = start + timedelta(weeks=1)
    week = ActivityFilters(
        after=datetime.combine(start, time(), zone), before=datetime.combine(end, time(), zone)
    )
    sports = await activities.sums_by_sport(session, user.id, week)
    listed = await activities.list_activities(
        session, user.id, limit=WEEK_MAX, offset=0, filters=week
    )
    unfinished = await activities.list_activities(
        session,
        user.id,
        limit=NEEDS_DOING_MAX,
        offset=0,
        filters=ActivityFilters(
            after=now - timedelta(days=NEEDS_DOING_DAYS),
            missing=tuple(push.Missing),
            known_presets=tuple(presets.ordered(user)),
            stretch_window_h=push.stretch_window(user),
        ),
    )
    await activities.fill_missing(session, user, [*listed.items, *unfinished.items])
    rules = rotation.rules(user)
    return HomeSummary(
        timezone=str(zone),
        today=today,
        week_start=start,
        week_end=end - timedelta(days=1),
        # Without a time zone (the phone's or the user's), today is the phone's as near as
        # the server can tell.
        steps=await _steps(session, user, today if tz or user.time_zone else None, start, end),
        total=ActivitySums(
            count=sum(b.count for b in sports),
            distance_m=sum(b.distance_m for b in sports),
            moving_time_s=sum(b.moving_time_s for b in sports),
            elapsed_time_s=sum(b.elapsed_time_s for b in sports),
            total_elevation_gain_m=sum(b.total_elevation_gain_m for b in sports),
        ),
        recent_weeks=await recent_weeks(session, user, start, zone),
        recent_garmin_devices=await recent_garmin_devices(session, user, start, zone),
        by_sport=[
            HomeSport(
                **b.model_dump(include=set(ActivitySums.model_fields)),
                sport_type=b.sport_type or "unknown",
            )
            for b in sports
        ],
        garmin_devices=await activities.garmin_devices(
            session, user.id, activities.conditions(user.id, week)
        ),
        activities=listed.items,
        needs_doing=unfinished.items,
        strava=await _strava(session, user),
        current_injuries=await injuries.current(session, user.id),
        rotation=await rotation.status(session, user, today, zone)
        if rules.days and rules.show_on_home
        else None,
    )


async def _steps(
    session: AsyncSession, user: User, today: date | None, start: date, end: date
) -> HomeSteps:
    """Today's steps (`today`, or the phone's today as `apple_health.phone_today` guesses it),
    the goal, and the week's so far."""
    day = today or await apple_health.phone_today(session, user.id)
    found = await apple_health.days(
        session, user.id, since=min(start, day), until=max(end - timedelta(days=1), day), limit=8
    )
    steps = {d.day: d.steps for d in found if d.steps is not None}
    week = sum(n for on, n in steps.items() if start <= on < end)
    return HomeSteps(day=day, steps=steps.get(day), goal=user.daily_step_goal, week=week)


async def _strava(session: AsyncSession, user: User) -> StravaAccountPublic | None:
    account = (
        await session.exec(select(StravaAccount).where(col(StravaAccount.user_id) == user.id))
    ).first()
    if account is None:
        return None
    return StravaAccountPublic.model_validate(
        account, update={"webhook": get_settings().strava_webhook_enabled}
    )
