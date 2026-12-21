"""Weather and air quality at the start of outdoor activities: which activities get them, the
lookups (sync, for jobs; see app/worker/followups.py) and the reads (async, for the API and
GUI).

There are four lookups (`Lookup`), each a job of its own and a row of its own (a `provider`
per row): weather from NWS, air quality from AirNow, and both from Open-Meteo, kept and shown
beside the others. Each is looked up for an activity when all of these hold:

- the server set its source up (NWS_USER_AGENT for weather, AIRNOW_API_KEY for air quality,
  OPEN_METEO for Open-Meteo's two);
- no superuser turned that source off for everyone (server_settings, from the Admin page or
  PATCH /admin/conditions);
- the activity's owner turned it on (`look_up_weather`, `look_up_air_quality`; Open-Meteo's
  also need `look_up_open_meteo`, for whichever of the two is on; all off by default);
- the activity is outdoors: not on a trainer, with a start location, of an outdoor sport type,
  and recent (FOLLOWUP_MAX_AGE_DAYS; for AirNow's air quality, AIRNOW_HISTORY_DAYS while
  AIRNOW_HISTORY is on, and for Open-Meteo's, OPEN_METEO_HISTORY_DAYS while OPEN_METEO_HISTORY
  is, which only "Look up missing" makes use of: new activities are recent anyway).

Jobs check all of them again when they run, so turning a source off stops jobs already queued.
"""

import dataclasses
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any

import structlog
from sqlalchemy import func, union
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.core.config import get_settings
from app.models import ActivityAirQuality, ActivityWeather, StravaActivity, User
from app.models.conditions import (
    AIRNOW,
    NWS,
    OPEN_METEO,
    AirQualityPublic,
    ConditionsSummary,
    LookupKindProgress,
    LookupProgress,
    WeatherPublic,
)
from app.models.server_setting import (
    ClientConditions,
    ConditionsSource,
    ConditionsSwitches,
    SourceSwitch,
)
from app.models.strava import ActivityPublic
from app.services import airnow, nws, open_meteo, server_settings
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


class Lookup(StrEnum):
    """One kind of lookup: its own job (id per activity), its own row (`provider`), its own
    results in terminator_conditions_lookups_total (`kind`)."""

    weather = "weather"  # NWS
    air_quality = "air_quality"  # AirNow
    open_meteo_weather = "open_meteo_weather"
    open_meteo_air_quality = "open_meteo_air_quality"


WEATHER_LOOKUPS = {Lookup.weather, Lookup.open_meteo_weather}
PROVIDERS = {
    Lookup.weather: NWS,
    Lookup.air_quality: AIRNOW,
    Lookup.open_meteo_weather: OPEN_METEO,
    Lookup.open_meteo_air_quality: OPEN_METEO,
}


def weather_configured() -> bool:
    return bool(get_settings().nws_user_agent)


def air_quality_configured() -> bool:
    return get_settings().airnow_api_key is not None


def any_configured() -> bool:
    return weather_configured() or air_quality_configured() or open_meteo.configured()


def _switch(configured: bool, enabled: Any) -> SourceSwitch:
    return SourceSwitch(
        configured=configured, enabled=bool(enabled), on=configured and bool(enabled)
    )


SWITCH_KEYS = (server_settings.WEATHER, server_settings.AIR_QUALITY, server_settings.OPEN_METEO)


def _switches(flags: dict[str, Any]) -> ConditionsSwitches:
    return ConditionsSwitches(
        weather=_switch(weather_configured(), flags[server_settings.WEATHER]),
        air_quality=_switch(air_quality_configured(), flags[server_settings.AIR_QUALITY]),
        open_meteo=_switch(open_meteo.configured(), flags[server_settings.OPEN_METEO]),
    )


def switches(session: Session) -> ConditionsSwitches:
    """Which sources are on for the whole server (users still opt in to each)."""
    return _switches(server_settings.read(session, *SWITCH_KEYS))


async def aswitches(session: AsyncSession) -> ConditionsSwitches:
    return _switches(await server_settings.aread(session, *SWITCH_KEYS))


async def set_switches(
    session: AsyncSession,
    by: uuid.UUID,
    weather: bool | None,
    air_quality: bool | None,
    open_meteo: bool | None = None,
) -> ConditionsSwitches:
    values = {
        server_settings.WEATHER: weather,
        server_settings.AIR_QUALITY: air_quality,
        server_settings.OPEN_METEO: open_meteo,
    }
    await server_settings.write(session, by, {k: v for k, v in values.items() if v is not None})
    log.info(
        "conditions.switches_set",
        by=str(by),
        weather=weather,
        air_quality=air_quality,
        open_meteo=open_meteo,
    )
    return await aswitches(session)


def wanted(on: ConditionsSwitches, user: User) -> frozenset[Lookup]:
    """The lookups the server and `user` have on: all three switches in one place, for queueing
    and for jobs when they run."""
    kinds = set()
    if on.weather.on and user.look_up_weather:
        kinds.add(Lookup.weather)
    if on.air_quality.on and user.look_up_air_quality:
        kinds.add(Lookup.air_quality)
    if on.open_meteo.on and user.look_up_open_meteo:
        if user.look_up_weather:
            kinds.add(Lookup.open_meteo_weather)
        if user.look_up_air_quality:
            kinds.add(Lookup.open_meteo_air_quality)
    return frozenset(kinds)


async def offered(session: AsyncSession) -> ClientConditions:
    """Which sources this server offers and how far back each reaches, for the phone app
    (GET /client-config), as the web app's Settings shows them."""
    on = await aswitches(session)
    days = get_settings().followup_max_age_days

    def source(switch: SourceSwitch, days_back: int) -> ConditionsSource:
        return ConditionsSource(**switch.model_dump(), days_back=days_back)

    return ClientConditions(
        weather=source(on.weather, days),
        air_quality=source(on.air_quality, air_quality_days()),
        open_meteo=source(on.open_meteo, open_meteo_days()),
    )


def air_quality_days() -> int:
    """How old an activity may be for AirNow's air quality: AIRNOW_HISTORY_DAYS while
    AIRNOW_HISTORY is on (AirNow keeps years of daily readings), else FOLLOWUP_MAX_AGE_DAYS
    like weather (NWS keeps about a week)."""
    settings = get_settings()
    if settings.airnow_history:
        return max(settings.airnow_history_days, settings.followup_max_age_days)
    return settings.followup_max_age_days


def open_meteo_days() -> int:
    """How old an activity may be for Open-Meteo's lookups: OPEN_METEO_HISTORY_DAYS while
    OPEN_METEO_HISTORY is on, else FOLLOWUP_MAX_AGE_DAYS."""
    settings = get_settings()
    if settings.open_meteo_history:
        return max(settings.open_meteo_history_days, settings.followup_max_age_days)
    return settings.followup_max_age_days


def days_for(kind: Lookup) -> int:
    """How old an activity may be for this lookup."""
    if kind is Lookup.air_quality:
        return air_quality_days()
    if kind in (Lookup.open_meteo_weather, Lookup.open_meteo_air_quality):
        return open_meteo_days()
    return get_settings().followup_max_age_days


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
    utc_offset: timedelta | None  # its local time's, from Strava's local start time


def _eligible(session: Session, activity_id: uuid.UUID, kind: Lookup) -> _Start | None:
    """Where and when the activity started, if this lookup still qualifies when its job runs
    (its owner or a superuser may have turned it off since it was queued, or the setting
    letting it reach this far back)."""
    activity = session.get(StravaActivity, activity_id)
    if activity is None or not outdoors_and_recent(activity, server_time.now(), days_for(kind)):
        return None
    user = session.get(User, activity.user_id)
    if user is None or kind not in wanted(switches(session), user):
        return None
    lat, lng, at = activity.start_lat, activity.start_lng, activity.start_date
    if lat is None or lng is None or at is None:  # outdoors_and_recent checked; for mypy
        return None
    return _Start(lat, lng, at, (activity.start_date_local or at).date(), _offset(activity))


def _offset(activity: StravaActivity) -> timedelta | None:
    """The activity's UTC offset where it started (its local start time less its start), to
    the quarter hour; None without a local start time, or one more than 14 hours off."""
    if activity.start_date_local is None or activity.start_date is None:
        return None
    utc = activity.start_date.astimezone(UTC).replace(tzinfo=None)
    seconds = (activity.start_date_local.replace(tzinfo=None) - utc).total_seconds()
    offset = timedelta(minutes=round(seconds / 900) * 15)
    return offset if abs(offset) <= timedelta(hours=14) else None


def _upsert(session: Session, table: Any, activity_id: uuid.UUID, values: dict[str, Any]) -> None:
    """Store a source's answer: one row per activity and `provider` (in `values`)."""
    row = {"id": uuid.uuid4(), "activity_id": activity_id, **values}
    # The database's clock (as on insert), which GET /changes compares with.
    update = {**values, "updated_at": func.now()}
    session.exec(
        insert(table)
        .values(**row)
        .on_conflict_do_update(index_elements=["activity_id", "provider"], set_=update)
    )
    session.commit()


def fetch_weather(session: Session, activity_id: uuid.UUID) -> str:
    """Look up and store NWS's weather at an activity's start. Returns what happened
    ("stored", or why it was skipped); NWS failures raise, so the job is retried."""
    start = _eligible(session, activity_id, Lookup.weather)
    if start is None:
        return "skipped"
    with nws.new_client() as client:
        try:
            found = nws.weather_at(client, get_redis(), start.lat, start.lng, start.at)
        except nws.WeatherNotFoundError as reason:
            log.info("conditions.no_weather", activity_id=str(activity_id), reason=str(reason))
            return "none"
    _upsert(session, ActivityWeather, activity_id, {**dataclasses.asdict(found), "provider": NWS})
    log.info("conditions.weather_stored", activity_id=str(activity_id), station=found.station_id)
    return "stored"


def fetch_air_quality(session: Session, activity_id: uuid.UUID) -> str:
    """Look up and store AirNow's air quality at an activity's start; like fetch_weather."""
    start = _eligible(session, activity_id, Lookup.air_quality)
    if start is None:
        return "skipped"
    with airnow.new_client() as client:
        try:
            found = airnow.air_quality_at(
                client, start.lat, start.lng, start.at, start.local_day, server_time.now()
            )
        except airnow.AirQualityNotFoundError as reason:
            log.info("conditions.no_air_quality", activity_id=str(activity_id), reason=str(reason))
            return "none"
    values = {**dataclasses.asdict(found), "provider": AIRNOW}
    _upsert(session, ActivityAirQuality, activity_id, values)
    log.info("conditions.air_quality_stored", activity_id=str(activity_id), aqi=found.aqi)
    return "stored"


def fetch_open_meteo_weather(session: Session, activity_id: uuid.UUID) -> str:
    """Look up and store Open-Meteo's weather at an activity's start; like fetch_weather."""
    start = _eligible(session, activity_id, Lookup.open_meteo_weather)
    if start is None:
        return "skipped"
    with open_meteo.new_client() as client:
        try:
            found = open_meteo.weather_at(client, start.lat, start.lng, start.at)
        except open_meteo.NothingFoundError as reason:
            log.info("conditions.no_weather", activity_id=str(activity_id), reason=str(reason))
            return "none"
    values = {**dataclasses.asdict(found), "provider": OPEN_METEO}
    _upsert(session, ActivityWeather, activity_id, values)
    log.info("conditions.weather_stored", activity_id=str(activity_id), provider=OPEN_METEO)
    return "stored"


def fetch_open_meteo_air_quality(session: Session, activity_id: uuid.UUID) -> str:
    """Look up and store Open-Meteo's air quality at an activity's start; like fetch_weather."""
    start = _eligible(session, activity_id, Lookup.open_meteo_air_quality)
    if start is None:
        return "skipped"
    with open_meteo.new_client() as client:
        try:
            found = open_meteo.air_quality_at(
                client, start.lat, start.lng, start.at, start.utc_offset
            )
        except open_meteo.NothingFoundError as reason:
            log.info("conditions.no_air_quality", activity_id=str(activity_id), reason=str(reason))
            return "none"
    values = {**dataclasses.asdict(found), "provider": OPEN_METEO}
    _upsert(session, ActivityAirQuality, activity_id, values)
    log.info("conditions.air_quality_stored", activity_id=str(activity_id), aqi=found.aqi)
    return "stored"


@dataclass(frozen=True)
class Missing:
    activity_id: uuid.UUID
    user_id: uuid.UUID
    kinds: frozenset[Lookup]  # the lookups it needs
    # Of those, the ones for an activity older than FOLLOWUP_MAX_AGE_DAYS (AIRNOW_HISTORY,
    # OPEN_METEO_HISTORY): they count against their source's hourly number.
    older: frozenset[Lookup] = frozenset()


def _stored(session: Session, table: Any, ids: list[uuid.UUID]) -> set[tuple[uuid.UUID, str]]:
    """(activity id, provider) of the rows already there, a thousand activities at a time."""
    found: set[tuple[uuid.UUID, str]] = set()
    for i in range(0, len(ids), 1000):
        batch = ids[i : i + 1000]
        query = select(table.activity_id, table.provider).where(col(table.activity_id).in_(batch))
        found.update((a, p) for a, p in session.exec(query))
    return found


def missing(session: Session, user_id: uuid.UUID | None = None) -> list[Missing]:
    """Eligible activities with a lookup not stored yet, for one user or (None) everyone,
    newest first: outdoors and recent (within each lookup's days_for), owned by someone who
    turned it on, while the server has it on. Read from our database only (no Strava calls):
    what "Look up missing" queues lookups for."""
    on = switches(session)
    if not (on.weather.on or on.air_quality.on or on.open_meteo.on):
        return []
    now = server_time.now()
    recent_days = get_settings().followup_max_age_days
    oldest = now - timedelta(days=max(days_for(k) for k in Lookup))
    query = (
        select(StravaActivity, User)
        .join(User, col(User.id) == col(StravaActivity.user_id))
        .where(
            col(StravaActivity.start_date) >= oldest,
            col(StravaActivity.sport_type).in_(OUTDOOR_SPORTS),
            col(StravaActivity.start_lat).is_not(None),
            col(User.look_up_weather) | col(User.look_up_air_quality),
        )
        .order_by(col(StravaActivity.start_date).desc())
    )
    if user_id is not None:
        query = query.where(col(StravaActivity.user_id) == user_id)
    rows = list(session.exec(query))
    ids = [activity.id for activity, _ in rows]
    stored = {
        Lookup.weather: _stored(session, ActivityWeather, ids),
        Lookup.air_quality: _stored(session, ActivityAirQuality, ids),
    }
    stored[Lookup.open_meteo_weather] = stored[Lookup.weather]
    stored[Lookup.open_meteo_air_quality] = stored[Lookup.air_quality]
    found = []
    for activity, user in rows:
        # Trainer, the future, each lookup's age: the same rules as the jobs'.
        kinds = frozenset(
            k
            for k in wanted(on, user)
            if (activity.id, PROVIDERS[k]) not in stored[k]
            and outdoors_and_recent(activity, now, days_for(k))
        )
        if kinds:
            older = frozenset(() if recent(activity, now, recent_days) else kinds)
            found.append(Missing(activity.id, user.id, kinds, older))
    return found


# Each lookup's rows, in the order shown: the observations (NWS, AirNow) first.
ORDER = {NWS: 0, AIRNOW: 0, OPEN_METEO: 1}


def ordered(rows: Iterable[Any]) -> list[Any]:
    """One activity's rows of a table, observations first."""
    return sorted(rows, key=lambda r: ORDER.get(r.provider, 2))


async def fill_summaries(session: AsyncSession, items: Sequence[ActivityPublic]) -> None:
    """Set each activity's `conditions_summary`: the first stored weather and air quality
    reading of each, in the order shown (one query per table for them all)."""
    if not items:
        return
    ids = [item.id for item in items]
    weather: dict[uuid.UUID, list[ActivityWeather]] = {}
    for row in await session.exec(
        select(ActivityWeather).where(col(ActivityWeather.activity_id).in_(ids))
    ):
        weather.setdefault(row.activity_id, []).append(row)
    air: dict[uuid.UUID, list[ActivityAirQuality]] = {}
    for reading in await session.exec(
        select(ActivityAirQuality).where(col(ActivityAirQuality.activity_id).in_(ids))
    ):
        air.setdefault(reading.activity_id, []).append(reading)
    for item in items:
        first_weather = next(iter(ordered(weather.get(item.id, []))), None)
        first_air = next(iter(ordered(air.get(item.id, []))), None)
        item.conditions_summary = ConditionsSummary.of(first_weather, first_air)


def changed_since(after: datetime) -> Any:
    """Activities whose weather or air quality was stored or replaced after `after` (for
    GET /changes, so a phone that already has the activity gets its summary). Never by
    touching the activity: its `updated_at` also decides which gear syncs fetch again."""
    return union(
        select(col(ActivityWeather.activity_id)).where(col(ActivityWeather.updated_at) > after),
        select(col(ActivityAirQuality.activity_id)).where(
            col(ActivityAirQuality.updated_at) > after
        ),
    )


# GET /activities/conditions/lookup-missing groups RQ's statuses as Admin > Jobs does, with
# `created` (made, not queued yet) as waiting; "gone" (Redis no longer has it) is finished.
_WAITING = {"created", "queued", "rate_limited", "scheduled", "deferred", "ready_to_enqueue"}
_FAILED = {"failed", "stopped", "canceled"}
_FINISHED = {"finished", "gone"}


async def progress(
    session: AsyncSession,
    at: datetime | None,
    lookups: Sequence[tuple[Lookup, uuid.UUID, str]],
    queueing: bool,
) -> LookupProgress:
    """A press's lookups (kind, activity, its job's status) counted, with which found a reading:
    its row is stored now (one query per table)."""
    ids = list({activity for _, activity, _ in lookups})
    stored: dict[Any, set[tuple[uuid.UUID, str]]] = {}
    for table in (ActivityWeather, ActivityAirQuality):
        query = select(col(table.activity_id), col(table.provider))
        if ids:
            rows = await session.exec(query.where(col(table.activity_id).in_(ids)))
            stored[table] = {(a, p) for a, p in rows}
        else:
            stored[table] = set()
    counts = dict.fromkeys(("waiting", "running", "finished", "failed", "found"), 0)
    by_kind: dict[str, LookupKindProgress] = {}
    for kind, activity, state in lookups:
        group = (
            "waiting"
            if state in _WAITING
            else "running"
            if state == "started"
            else "failed"
            if state in _FAILED
            else "finished"  # finished, or gone
        )
        counts[group] += 1
        table = ActivityWeather if kind in WEATHER_LOOKUPS else ActivityAirQuality
        found = (activity, PROVIDERS[kind]) in stored[table]
        counts["found"] += found
        row = by_kind.setdefault(kind.value, LookupKindProgress(lookups=0, found=0))
        row.lookups += 1
        row.found += found
    return LookupProgress(
        asked_at=at,
        queueing=queueing,
        lookups=len(lookups),
        done=not queueing and counts["waiting"] == counts["running"] == 0,
        by_kind=by_kind,
        **counts,
    )


async def for_activity(
    session: AsyncSession, activity_id: uuid.UUID
) -> tuple[list[WeatherPublic], list[AirQualityPublic]]:
    """What each source found for an activity, observations first; empty if nothing."""
    weather = await session.exec(
        select(ActivityWeather).where(ActivityWeather.activity_id == activity_id)
    )
    air = await session.exec(
        select(ActivityAirQuality).where(ActivityAirQuality.activity_id == activity_id)
    )
    return (
        [WeatherPublic.model_validate(w, from_attributes=True) for w in ordered(weather)],
        [AirQualityPublic.model_validate(a, from_attributes=True) for a in ordered(air)],
    )
