"""Follow-up work for new activities: where it starts from, and its jobs.

Syncs and webhook events call `new_activities` with the ids of activities stored for the first
time, after they're committed (one call per batch; a full sync makes many). Updates to
activities already here don't count.

Each new outdoor activity that started recently gets a weather job (NWS) if its owner turned
on `look_up_weather`, and an air quality job (AirNow) if they turned on `look_up_air_quality`,
for whichever sources are on for the server (set up, and not turned off by a superuser; see
services/conditions.py). Keep this quick and never call third parties from it: it runs
inside the sync job, so the lookups are jobs of their own.

Each activity is reported once, and a lookup job only overwrites its activity's row, so these
are plain `enqueue`s with a job id per activity rather than `enqueue_once` (whose claims would
stay in Redis, one per activity, for good).
"""

import uuid

import structlog
from rq import RateLimit, Retry
from sqlmodel import col, select

from app.core import time as server_time
from app.core.db import sync_session
from app.models import StravaActivity, User
from app.services import conditions
from app.worker.queue import enqueue, get_queue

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
        if weather:
            enqueue(
                queue,
                fetch_weather,
                str(activity_id),
                user_id=user_id,
                job_id=f"weather-{activity_id}",
                rate_limit=NWS_LIMIT,
                retry=RETRY,
            )
        if air:
            enqueue(
                queue,
                fetch_air_quality,
                str(activity_id),
                user_id=user_id,
                job_id=f"air-quality-{activity_id}",
                rate_limit=AIRNOW_LIMIT,
                retry=RETRY,
            )
    log.info("conditions.queued", user_id=str(user_id), count=len(chosen))
