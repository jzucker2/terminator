"""Follow-up work for new activities: where it starts from, and its jobs.

Syncs and webhook events call `new_activities` with the ids of activities stored for the first
time, after they're committed (one call per batch; a full sync makes many). Updates to
activities already here don't count.

Each new outdoor activity that started recently gets a weather job (NWS) if its owner turned
on `look_up_weather`, and an air quality job (AirNow) if they turned on `look_up_air_quality`,
for whichever sources are on for the server (set up, and not turned off by a superuser; see
services/conditions.py). Keep this quick and never call third parties from it: it runs
inside the sync job, so the lookups are jobs of their own.

A lookup job only overwrites its activity's row, so these use `enqueue_unless_active` with a
job id per activity (skipped while one is pending; "look up missing" may ask again) rather
than `enqueue_once`, whose claims would stay in Redis, one per activity, for good.
"""

import uuid

import structlog
from rq import Queue, RateLimit, Retry
from sqlmodel import col, select

from app.core import time as server_time
from app.core.db import sync_session
from app.models import StravaActivity, User
from app.services import conditions
from app.worker.queue import enqueue_unless_active, get_queue

log = structlog.get_logger(__name__)

# Each source's jobs run one at a time across all users: politer to free services, and well
# inside AirNow's hourly request limit.
NWS_LIMIT = RateLimit("nws", 1)
AIRNOW_LIMIT = RateLimit("airnow", 1)
# When a source fails (it's down, or answers 5xx), try again later.
RETRY = Retry(max=3, interval=[60, 600, 3600])


def fetch_weather(activity_id: str) -> str:
    with sync_session() as session:
        return conditions.fetch_weather(session, uuid.UUID(activity_id))


def fetch_air_quality(activity_id: str) -> str:
    with sync_session() as session:
        return conditions.fetch_air_quality(session, uuid.UUID(activity_id))


def new_activities(user_id: uuid.UUID, activity_ids: list[uuid.UUID]) -> None:
    log.info("activities.new", user_id=str(user_id), count=len(activity_ids))
    if not activity_ids or not (
        conditions.weather_configured() or conditions.air_quality_configured()
    ):
        return
    with sync_session() as session:
        user = session.get(User, user_id)
        if user is None:
            return
        on = conditions.switches(session)
        weather = on.weather.on and user.look_up_weather
        air = on.air_quality.on and user.look_up_air_quality
        if not (weather or air):
            return
        now = server_time.now()
        found = session.exec(select(StravaActivity).where(col(StravaActivity.id).in_(activity_ids)))
        chosen = [a.id for a in found if conditions.outdoors_and_recent(a, now)]
    if not chosen:
        return
    queue = get_queue()
    for activity_id in chosen:
        queue_lookups(queue, activity_id, user_id, weather=weather, air_quality=air)
    log.info("conditions.queued", user_id=str(user_id), count=len(chosen))


def queue_lookups(
    queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID, *, weather: bool, air_quality: bool
) -> int:
    """Queue an activity's lookups (one job per source, id per activity, skipped while one is
    already pending). Returns how many were queued."""
    queued = 0
    if weather:
        job = enqueue_unless_active(
            queue,
            f"weather-{activity_id}",
            fetch_weather,
            str(activity_id),
            user_id=user_id,
            rate_limit=NWS_LIMIT,
            retry=RETRY,
        )
        queued += job is not None
    if air_quality:
        job = enqueue_unless_active(
            queue,
            f"air-quality-{activity_id}",
            fetch_air_quality,
            str(activity_id),
            user_id=user_id,
            rate_limit=AIRNOW_LIMIT,
            retry=RETRY,
        )
        queued += job is not None
    return queued


def missing_key(user_id: uuid.UUID | str | None) -> str:
    """One "look up missing" at a time per user (or for everyone, from the Admin page)."""
    return f"conditions:missing:{user_id or 'all'}"


def lookup_missing(user_id: str | None = None) -> dict[str, int]:
    """Queue lookups for eligible activities with no weather or air quality yet (see
    conditions.missing), for one user or everyone. Reads our database only, never Strava; the
    lookups themselves are the usual jobs, with their rate limits and retries."""
    with sync_session() as session:
        found = conditions.missing(session, uuid.UUID(user_id) if user_id else None)
    queue = get_queue()
    queued = sum(
        queue_lookups(queue, m.activity_id, m.user_id, weather=m.weather, air_quality=m.air_quality)
        for m in found
    )
    log.info("conditions.missing_queued", user_id=user_id, activities=len(found), jobs=queued)
    return {"activities": len(found), "queued": queued}
