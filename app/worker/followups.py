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

Each recent activity (any sport, indoors too) also gets a `send_webhook` job for each webhook
its owner set (services/webhooks.py). It waits for that activity's lookups (RQ dependencies,
failures allowed), so the POST includes the weather and air quality, or goes without them if a
lookup fails or is skipped. A lookup waiting for a retry holds its webhooks back until it
succeeds or gives up.
"""

import uuid

import structlog
from rq import Queue, RateLimit, Retry, get_current_job
from rq.job import Job
from sqlmodel import col, select

from app.core import time as server_time
from app.core.db import sync_session
from app.models import StravaActivity, User
from app.services import conditions, webhooks
from app.worker.queue import Enqueued, enqueue_unless_active, get_queue

log = structlog.get_logger(__name__)

# Each source's jobs run one at a time across all users: politer to free services, and well
# inside AirNow's hourly request limit.
NWS_LIMIT = RateLimit("nws", 1)
AIRNOW_LIMIT = RateLimit("airnow", 1)
# When a source fails (it's down, or answers 5xx), try again later.
RETRY = Retry(max=3, interval=[60, 600, 3600])
# Webhook deliveries: a few at once across all users, so one slow receiver can't hold up the
# rest for long; a failed one (no answer, or not 2xx) tries again over about 7 hours.
WEBHOOK_LIMIT = RateLimit("webhooks", 4)
WEBHOOK_RETRY = Retry(max=4, interval=[60, 600, 3600, 6 * 3600])


def fetch_weather(activity_id: str) -> str:
    with sync_session() as session:
        return conditions.fetch_weather(session, uuid.UUID(activity_id))


def fetch_air_quality(activity_id: str) -> str:
    with sync_session() as session:
        return conditions.fetch_air_quality(session, uuid.UUID(activity_id))


def send_webhook(webhook_id: str, event: str, delivery_id: str, activity_id: str | None) -> str:
    job = get_current_job()
    with sync_session() as session:
        return webhooks.deliver(
            session,
            uuid.UUID(webhook_id),
            event,
            delivery_id,
            uuid.UUID(activity_id) if activity_id else None,
            # RQ counts retries down; none left means a failure now is the delivery's last.
            last_attempt=job is None or not job.retries_left,
        )


def new_activities(user_id: uuid.UUID, activity_ids: list[uuid.UUID]) -> None:
    log.info("activities.new", user_id=str(user_id), count=len(activity_ids))
    if not activity_ids:
        return
    with sync_session() as session:
        user = session.get(User, user_id)
        if user is None:
            return
        hooks = webhooks.ids_for(session, user_id) if webhooks.enabled(session) else []
        weather = air = False
        if conditions.weather_configured() or conditions.air_quality_configured():
            on = conditions.switches(session)
            weather = on.weather.on and user.look_up_weather
            air = on.air_quality.on and user.look_up_air_quality
        if not (weather or air or hooks):
            return
        now = server_time.now()
        found = session.exec(select(StravaActivity).where(col(StravaActivity.id).in_(activity_ids)))
        rows = [a for a in found if conditions.recent(a, now)]
        recent = [a.id for a in rows]
        outdoors = {a.id for a in rows if conditions.outdoors_and_recent(a, now)}
    queue = get_queue()
    looked_up = 0
    for activity_id in recent:
        lookups: list[str] = []
        if activity_id in outdoors and (weather or air):
            _, lookups = queue_lookups(
                queue, activity_id, user_id, weather=weather, air_quality=air
            )
            looked_up += 1
        for hook in hooks:
            queue_webhook(queue, hook, user_id, activity_id, after=lookups)
    if looked_up:
        log.info("conditions.queued", user_id=str(user_id), count=looked_up)
    if hooks and recent:
        log.info(
            "webhooks.queued", user_id=str(user_id), activities=len(recent), webhooks=len(hooks)
        )


def queue_lookups(
    queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID, *, weather: bool, air_quality: bool
) -> tuple[int, list[str]]:
    """Queue an activity's lookups (one job per source, id per activity, skipped while one is
    already pending). Returns how many were queued, and the ids of its lookups now pending,
    new or not, for webhooks to wait for."""
    queued, pending = 0, []
    for wanted, job_id, func, limit in (
        (weather, f"weather-{activity_id}", fetch_weather, NWS_LIMIT),
        (air_quality, f"air-quality-{activity_id}", fetch_air_quality, AIRNOW_LIMIT),
    ):
        if wanted:
            job = enqueue_unless_active(
                queue,
                job_id,
                func,
                str(activity_id),
                user_id=user_id,
                rate_limit=limit,
                retry=RETRY,
            )
            queued += job is not None
            pending.append(job_id)
    return queued, pending


def queue_webhook(
    queue: Queue,
    webhook_id: uuid.UUID,
    user_id: uuid.UUID,
    activity_id: uuid.UUID | None,
    after: list[str] | None = None,
) -> bool:
    """Queue one delivery: an activity's (after the jobs in `after`, however they end), or a
    ping if `activity_id` is None. One job id per webhook and activity, skipped while one is
    pending. Returns whether it was queued."""
    event = webhooks.ACTIVITY_CREATED if activity_id else webhooks.PING
    job = enqueue_unless_active(
        queue,
        webhook_job_id(webhook_id, activity_id),
        send_webhook,
        str(webhook_id),
        event,
        uuid.uuid4().hex,
        str(activity_id) if activity_id else None,
        user_id=user_id,
        rate_limit=WEBHOOK_LIMIT,
        retry=WEBHOOK_RETRY,
        after=after,
        timeout=webhooks.DELIVERY_LIMIT_S,
    )
    return job is not None


def webhook_job_id(webhook_id: uuid.UUID, activity_id: uuid.UUID | None) -> str:
    return f"webhook-{webhook_id}-{activity_id or 'ping'}"


def ping_webhook(queue: Queue, webhook_id: uuid.UUID, user_id: uuid.UUID) -> Enqueued:
    """Queue a test delivery (a `ping`), unless one for this webhook is still pending."""
    created = queue_webhook(queue, webhook_id, user_id, None)
    job = Job.fetch(
        webhook_job_id(webhook_id, None), connection=queue.connection, serializer=queue.serializer
    )
    return Enqueued(job.id, job.get_status().value, created=created)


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
        queue_lookups(
            queue, m.activity_id, m.user_id, weather=m.weather, air_quality=m.air_quality
        )[0]
        for m in found
    )
    log.info("conditions.missing_queued", user_id=user_id, activities=len(found), jobs=queued)
    return {"activities": len(found), "queued": queued}
