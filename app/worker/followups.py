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

Each recent activity (any sport, indoors too) without full details yet gets a `fetch_details`
job (one Strava call: calories, the description, ...). One from a Strava webhook event was
fetched in full already, so it gets none.

Each recent activity also gets a `send_webhook` job for each webhook its owner set
(services/webhooks.py). It waits for that activity's details and lookups (RQ dependencies,
failures allowed), so the POST includes them, or goes without them if one fails or is skipped.
One waiting for a retry holds its webhooks back until it succeeds or gives up.

`backfill_details` queues details jobs for older activities ("the last N"), spaced out so they
leave most of Strava's rate limit to syncs.
"""

import time
import uuid
from datetime import UTC, datetime

import structlog
from redis import Redis
from redis.exceptions import WatchError
from rq import Queue, RateLimit, Retry, get_current_job
from rq.job import Job
from sqlmodel import col, select

from app.core import time as server_time
from app.core.db import sync_session
from app.models import StravaActivity, User
from app.services import conditions, strava, webhooks
from app.worker.queue import Enqueued, active_ids, enqueue_unless_active, get_queue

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
# Full details: one Strava call each, one at a time across all users. Strava's limits reset
# every 15 minutes (and daily), so a job that finds them used up tries again after 15 minutes,
# then 30, then an hour; webhooks waiting for it go without details after that.
DETAILS_LIMIT = RateLimit("strava-details", 1)
DETAILS_RETRY = Retry(max=3, interval=[15 * 60, 30 * 60, 60 * 60])
# After a rate-limited answer, details jobs don't ask Strava for this long (they fail and
# retry instead), so a backfill doesn't keep spending requests on refusals.
DETAILS_PAUSE_KEY = "strava:details:paused"
DETAILS_PAUSE_S = 15 * 60
# Backfills start one details job every DETAILS_SPACING_S seconds (45 per 15 minutes, across
# all users and runs; Strava allows about 100 reads per 15 minutes for the whole app), and
# queue at most BACKFILL_MAX activities per run.
DETAILS_SPACING_S = 20
DETAILS_NEXT_KEY = "strava:details:next_at"
BACKFILL_MAX = 100
# A backfill reads candidates this many at a time, until it has enough without a job pending.
BACKFILL_PAGE = 500


def fetch_weather(activity_id: str) -> str:
    with sync_session() as session:
        return conditions.fetch_weather(session, uuid.UUID(activity_id))


def fetch_air_quality(activity_id: str) -> str:
    with sync_session() as session:
        return conditions.fetch_air_quality(session, uuid.UUID(activity_id))


class DetailsPausedError(Exception):
    """Strava rate-limited a details job a moment ago; this one waits for its retry."""


def fetch_details(activity_id: str, only_missing: bool = True) -> str:
    """Fetch and store an activity's full details (strava.fetch_details). Raises, so RQ
    retries it, when Strava's rate limit is used up or Strava can't be asked."""
    redis: Redis = get_queue().connection
    if redis.exists(DETAILS_PAUSE_KEY):
        raise DetailsPausedError("Strava's rate limit was used up a moment ago")
    with sync_session() as session:
        try:
            return strava.fetch_details(session, uuid.UUID(activity_id), only_missing=only_missing)
        except strava.DetailsRateLimitedError:
            redis.set(DETAILS_PAUSE_KEY, "1", ex=DETAILS_PAUSE_S)
            log.warning("strava.details_rate_limited", activity_id=activity_id)
            raise


def details_job_id(activity_id: uuid.UUID) -> str:
    return f"details-{activity_id}"


def queue_details(
    queue: Queue,
    activity_id: uuid.UUID,
    user_id: uuid.UUID | None,
    *,
    only_missing: bool = True,
    at: datetime | None = None,
) -> bool:
    """Queue an activity's details job (one id per activity, skipped while one is pending),
    now or at `at`. Returns whether it was queued."""
    job = enqueue_unless_active(
        queue,
        details_job_id(activity_id),
        fetch_details,
        str(activity_id),
        only_missing,
        user_id=user_id,
        rate_limit=DETAILS_LIMIT,
        retry=DETAILS_RETRY,
        at=at,
    )
    return job is not None


def request_details(queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID) -> Enqueued:
    """Queue a details job for one of the user's activities (fetching again even if it has
    details), unless one is pending; either way, that job. The caller checks ownership."""
    created = queue_details(queue, activity_id, user_id, only_missing=False)
    job = Job.fetch(
        details_job_id(activity_id), connection=queue.connection, serializer=queue.serializer
    )
    return Enqueued(job.id, job.get_status().value, created=created)


def reserve_slots(redis: Redis, count: int, now: float | None = None) -> float:
    """Reserve `count` start times DETAILS_SPACING_S apart, after any already reserved (by
    earlier backfills, for anyone). Returns the first (a Unix time, now at the earliest)."""
    for _ in range(10):
        with redis.pipeline() as pipe:
            try:
                pipe.watch(DETAILS_NEXT_KEY)  # type: ignore[no-untyped-call]
                held = pipe.get(DETAILS_NEXT_KEY)
                current = time.time() if now is None else now
                start = max(current, float(held or 0))
                end = start + count * DETAILS_SPACING_S
                pipe.multi()
                # Kept a while past the last slot; once it has passed, the next run starts now.
                pipe.set(DETAILS_NEXT_KEY, repr(end), ex=int(end - current) + 3600)
                pipe.execute()
                return start
            except WatchError:
                continue
    raise RuntimeError("could not reserve details slots")


def backfill_key(user_id: uuid.UUID | str | None) -> str:
    """One details backfill at a time per user (or for everyone, from the Admin page)."""
    return f"strava:details-backfill:{user_id or 'all'}"


def backfill_details(user_id: str | None, count: int) -> dict[str, int]:
    """Queue details jobs for the newest `count` (at most BACKFILL_MAX) activities without full
    details, for one user or everyone (strava.missing_details: our database only, never
    Strava). Activities with a details job pending already are passed over, however many there
    are (an earlier backfill's, still scheduled), so running it again takes the next ones. The
    jobs start DETAILS_SPACING_S apart."""
    count = max(1, min(count, BACKFILL_MAX))
    queue = get_queue()
    owner_id = uuid.UUID(user_id) if user_id else None
    chosen: list[tuple[uuid.UUID, uuid.UUID]] = []
    offset = 0
    with sync_session() as session:
        while len(chosen) < count:
            page = strava.missing_details(session, owner_id, limit=BACKFILL_PAGE, offset=offset)
            pending = active_ids(queue, [details_job_id(a) for a, _ in page])
            chosen += [(a, u) for a, u in page if details_job_id(a) not in pending]
            if len(page) < BACKFILL_PAGE:
                break
            offset += BACKFILL_PAGE
    chosen = chosen[:count]
    start = reserve_slots(queue.connection, len(chosen)) if chosen else 0.0
    queued = 0
    for i, (activity_id, owner) in enumerate(chosen):
        at = datetime.fromtimestamp(start + i * DETAILS_SPACING_S, UTC)
        queued += queue_details(queue, activity_id, owner, at=at)
    log.info("strava.details_backfill_queued", user_id=user_id, wanted=count, queued=queued)
    return {"queued": queued}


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
        now = server_time.now()
        found = session.exec(select(StravaActivity).where(col(StravaActivity.id).in_(activity_ids)))
        rows = [a for a in found if conditions.recent(a, now)]
        recent = [a.id for a in rows]
        outdoors = {a.id for a in rows if conditions.outdoors_and_recent(a, now)}
        no_details = {a.id for a in rows if a.details_fetched_at is None}
    if not recent:
        return
    queue = get_queue()
    looked_up = 0
    for activity_id in recent:
        pending: list[str] = []
        if activity_id in no_details:
            queue_details(queue, activity_id, user_id)
            pending.append(details_job_id(activity_id))
        if activity_id in outdoors and (weather or air):
            _, lookups = queue_lookups(
                queue, activity_id, user_id, weather=weather, air_quality=air
            )
            pending += lookups
            looked_up += 1
        for hook in hooks:
            queue_webhook(queue, hook, user_id, activity_id, after=pending)
    if no_details:
        log.info("strava.details_queued", user_id=str(user_id), count=len(no_details))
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
