"""Weather and air quality at the start of outdoor activities: which activities get them, the
lookups (sync, for jobs; see app/worker/followups.py) and the reads (async, for the API and
GUI).

Each source (weather from NWS, air quality from AirNow) is looked up for an activity when all
of these hold:

- the server set it up (NWS_USER_AGENT for weather, AIRNOW_API_KEY for air quality);
- no superuser turned it off for everyone (server_settings, from the Admin page or
  PATCH /admin/conditions);
- the activity's owner turned it on (`look_up_weather`, `look_up_air_quality`; off by default);
- the activity is outdoors: not on a trainer, with a start location, of an outdoor sport type,
  and recent (FOLLOWUP_MAX_AGE_DAYS; for air quality, AIRNOW_HISTORY_DAYS while AIRNOW_HISTORY
  is on, which only "Look up missing" makes use of: new activities are recent anyway).

Jobs check all of them again when they run, so turning a source off stops jobs already queued.
"""

import dataclasses
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.core.config import get_settings
from app.models import ActivityAirQuality, ActivityWeather, StravaActivity, User
from app.models.conditions import AirQualityPublic, WeatherPublic
from app.models.server_setting import ConditionsSwitches, SourceSwitch
from app.services import airnow, nws, server_settings
from app.worker.queue import get_redis

log = structlog.get_logger(__name__)

# Sport types done outdoors. Virtual and gym ones never are; these may still have been done
# indoors, which `trainer` or a missing start location tells.
OUTDOOR_SPORTS = frozenset(
    {
        "AlpineSki",
        "BackcountrySki",
        "Canoeing",
        "EBikeRide",
        "EMountainBikeRide",
        "Golf",
        "GravelRide",
        "Handcycle",
        "Hike",
        "IceSkate",
        "InlineSkate",
        "Kayaking",
        "Kitesurf",
        "MountainBikeRide",
        "NordicSki",
        "Ride",
        "RockClimbing",
        "RollerSki",
        "Rowing",
        "Run",
        "Sail",
        "Skateboard",
        "Snowboard",
        "Snowshoe",
        "StandUpPaddling",
        "Surfing",
        "Swim",
        "TrailRun",
        "Velomobile",
        "Walk",
        "Wheelchair",
        "Windsurf",
    }
)


def weather_configured() -> bool:
    return bool(get_settings().nws_user_agent)


def air_quality_configured() -> bool:
    return get_settings().airnow_api_key is not None


def _switches(flags: dict[str, Any]) -> ConditionsSwitches:
    weather, air = weather_configured(), air_quality_configured()
    on_weather, on_air = (
        bool(flags[server_settings.WEATHER]),
        bool(flags[server_settings.AIR_QUALITY]),
    )
    return ConditionsSwitches(
        weather=SourceSwitch(configured=weather, enabled=on_weather, on=weather and on_weather),
        air_quality=SourceSwitch(configured=air, enabled=on_air, on=air and on_air),
    )


def switches(session: Session) -> ConditionsSwitches:
    """Which sources are on for the whole server (users still opt in to each)."""
    return _switches(
        server_settings.read(session, server_settings.WEATHER, server_settings.AIR_QUALITY)
    )


async def aswitches(session: AsyncSession) -> ConditionsSwitches:
    keys = (server_settings.WEATHER, server_settings.AIR_QUALITY)
    return _switches(await server_settings.aread(session, *keys))


async def set_switches(
    session: AsyncSession, by: uuid.UUID, weather: bool | None, air_quality: bool | None
) -> ConditionsSwitches:
    values = {server_settings.WEATHER: weather, server_settings.AIR_QUALITY: air_quality}
    await server_settings.write(session, by, {k: v for k, v in values.items() if v is not None})
    log.info("conditions.switches_set", by=str(by), weather=weather, air_quality=air_quality)
    return await aswitches(session)


def air_quality_days() -> int:
    """How old an activity may be for an air quality lookup: AIRNOW_HISTORY_DAYS while
    AIRNOW_HISTORY is on (AirNow keeps years of daily readings), else FOLLOWUP_MAX_AGE_DAYS
    like weather (NWS keeps about a week)."""
    settings = get_settings()
    if settings.airnow_history:
        return max(settings.airnow_history_days, settings.followup_max_age_days)
    return settings.followup_max_age_days


def recent(activity: StravaActivity, now: datetime, days: int | None = None) -> bool:
    """Whether an activity started recently enough for follow-ups (within `days`, by default
    FOLLOWUP_MAX_AGE_DAYS), so a full sync's history gets none."""
    if activity.start_date is None:
        return False
    age = now - activity.start_date
    return timedelta(0) <= age <= timedelta(days=days or get_settings().followup_max_age_days)


def outdoors_and_recent(activity: StravaActivity, now: datetime, days: int | None = None) -> bool:
    """Whether an activity is one to look conditions up for (its owner's choice aside)."""
    if activity.trainer or activity.start_lat is None or activity.start_lng is None:
        return False
    if activity.sport_type not in OUTDOOR_SPORTS:
        return False
    return recent(activity, now, days)


@dataclass(frozen=True)
class _Start:
    lat: float
    lng: float
    at: datetime
    local_day: date  # where it happened


def _eligible(
    session: Session, activity_id: uuid.UUID, opted_in: str, days: int | None = None
) -> _Start | None:
    """Where and when the activity started, if it still qualifies when the job runs (its
    owner may have turned the source off since it was queued). `opted_in` names the User
    field for the source (look_up_weather or look_up_air_quality), `days` how old it may be."""
    activity = session.get(StravaActivity, activity_id)
    if activity is None or not outdoors_and_recent(activity, server_time.now(), days):
        return None
    user = session.get(User, activity.user_id)
    if user is None or not getattr(user, opted_in):
        return None
    lat, lng, at = activity.start_lat, activity.start_lng, activity.start_date
    if lat is None or lng is None or at is None:  # outdoors_and_recent checked; for mypy
        return None
    return _Start(lat, lng, at, (activity.start_date_local or at).date())


def _upsert(session: Session, table: Any, activity_id: uuid.UUID, values: dict[str, Any]) -> None:
    row = {"id": uuid.uuid4(), "activity_id": activity_id, **values}
    update = {**values, "updated_at": datetime.now(UTC)}
    session.exec(
        insert(table)
        .values(**row)
        .on_conflict_do_update(index_elements=["activity_id"], set_=update)
    )
    session.commit()


def fetch_weather(session: Session, activity_id: uuid.UUID) -> str:
    """Look up and store the weather at an activity's start. Returns what happened ("stored",
    or why it was skipped); NWS failures raise, so the job is retried."""
    start = _eligible(session, activity_id, "look_up_weather")
    if start is None or not switches(session).weather.on:
        return "skipped"
    with nws.new_client() as client:
        try:
            found = nws.weather_at(client, get_redis(), start.lat, start.lng, start.at)
        except nws.WeatherNotFoundError as reason:
            log.info("conditions.no_weather", activity_id=str(activity_id), reason=str(reason))
            return "none"
    _upsert(session, ActivityWeather, activity_id, dataclasses.asdict(found))
    log.info("conditions.weather_stored", activity_id=str(activity_id), station=found.station_id)
    return "stored"


def fetch_air_quality(session: Session, activity_id: uuid.UUID) -> str:
    """Look up and store the air quality at an activity's start; like fetch_weather."""
    start = _eligible(session, activity_id, "look_up_air_quality", air_quality_days())
    if start is None or not switches(session).air_quality.on:
        return "skipped"
    with airnow.new_client() as client:
        try:
            found = airnow.air_quality_at(
                client, start.lat, start.lng, start.at, start.local_day, server_time.now()
            )
        except airnow.AirQualityNotFoundError as reason:
            log.info("conditions.no_air_quality", activity_id=str(activity_id), reason=str(reason))
            return "none"
    _upsert(session, ActivityAirQuality, activity_id, dataclasses.asdict(found))
    log.info("conditions.air_quality_stored", activity_id=str(activity_id), aqi=found.aqi)
    return "stored"


@dataclass(frozen=True)
class Missing:
    activity_id: uuid.UUID
    user_id: uuid.UUID
    weather: bool  # needs a weather lookup
    air_quality: bool  # needs an air quality lookup
    # The air quality lookup is for an activity older than FOLLOWUP_MAX_AGE_DAYS (AIRNOW_HISTORY):
    # it counts against AIRNOW_HISTORY_PER_HOUR.
    older: bool = False


def missing(session: Session, user_id: uuid.UUID | None = None) -> list[Missing]:
    """Eligible activities with no weather or air quality stored yet, for one user or (None)
    everyone, newest first: outdoors and recent (for air quality, within air_quality_days),
    owned by someone who turned that source on, while it's on for the server. Read from our
    database only (no Strava calls): what "Look up missing" queues lookups for."""
    on = switches(session)
    if not (on.weather.on or on.air_quality.on):
        return []
    now = server_time.now()
    weather_days = get_settings().followup_max_age_days
    air_days = air_quality_days() if on.air_quality.on else weather_days
    oldest = now - timedelta(days=max(weather_days, air_days))
    query = (
        select(StravaActivity, User, ActivityWeather.id, ActivityAirQuality.id)
        .join(User, col(User.id) == col(StravaActivity.user_id))
        .outerjoin(ActivityWeather, col(ActivityWeather.activity_id) == col(StravaActivity.id))
        .outerjoin(
            ActivityAirQuality, col(ActivityAirQuality.activity_id) == col(StravaActivity.id)
        )
        .where(
            col(StravaActivity.start_date) >= oldest,
            col(StravaActivity.sport_type).in_(OUTDOOR_SPORTS),
            col(StravaActivity.start_lat).is_not(None),
            (col(User.look_up_weather) & (col(ActivityWeather.id).is_(None)))
            | (col(User.look_up_air_quality) & (col(ActivityAirQuality.id).is_(None))),
        )
        .order_by(col(StravaActivity.start_date).desc())
    )
    if user_id is not None:
        query = query.where(col(StravaActivity.user_id) == user_id)
    found = []
    for activity, user, weather_id, air_id in session.exec(query):
        # Trainer, the future: the same rules as the jobs'.
        recent_enough = outdoors_and_recent(activity, now, weather_days)
        weather = recent_enough and on.weather.on and user.look_up_weather and weather_id is None
        air = (
            outdoors_and_recent(activity, now, air_days)
            and on.air_quality.on
            and user.look_up_air_quality
            and air_id is None
        )
        if weather or air:
            found.append(
                Missing(activity.id, user.id, weather, air, older=air and not recent_enough)
            )
    return found


async def for_activity(
    session: AsyncSession, activity_id: uuid.UUID
) -> tuple[WeatherPublic | None, AirQualityPublic | None]:
    """What was found for an activity, if anything."""
    weather = (
        await session.exec(
            select(ActivityWeather).where(ActivityWeather.activity_id == activity_id)
        )
    ).first()
    air = (
        await session.exec(
            select(ActivityAirQuality).where(ActivityAirQuality.activity_id == activity_id)
        )
    ).first()
    return (
        WeatherPublic.model_validate(weather, from_attributes=True) if weather else None,
        AirQualityPublic.model_validate(air, from_attributes=True) if air else None,
    )
