"""Follow-up work for new activities: where it starts from, and its jobs.

Syncs and webhook events call `new_activities` with the ids of activities stored for the first
time, after they're committed (one call per batch; a full sync makes many). Updates to
activities already here don't count.

Each new outdoor activity that started recently gets a weather job (NWS) if its owner turned
on `look_up_weather`, and an air quality job (AirNow) if they turned on `look_up_air_quality`,
and Open-Meteo's of whichever of those is on if they also turned on `look_up_open_meteo`, for
whichever sources are on for the server (set up, and not turned off by a superuser; see
services/conditions.py `wanted`). Keep this quick and never call third parties from it: it runs
inside the sync job, so the lookups are jobs of their own.

A lookup job only overwrites its activity's row, so these use `enqueue_unless_active` with a
job id per activity (skipped while one is pending; "look up missing" may ask again) rather
than `enqueue_once`, whose claims would stay in Redis, one per activity, for good.

Each recent activity (any sport, indoors too) without full details yet gets a `fetch_details`
job (one Strava call: calories, the description, ...). One from a Strava webhook event was
fetched in full already, so it gets none.

Each recent run, workout or yoga session gets a `send_push` job if its owner turned on
notifications (services/push.py), which decides when it runs whether there's anything to send.
A recent run also gets a `send_stretch_reminder` job, scheduled for a while after it ends
(`push.stretch_reminder_at`), unless its owner turned the post-run stretch off; it sends only
if there's still no stretch then and the window hasn't passed.

Each recent activity also gets a `send_webhook` job for each webhook its owner set
(services/webhooks.py). It waits for that activity's details and lookups (RQ dependencies,
failures allowed), so the POST includes them, or goes without them if one fails or is skipped.
One waiting for a retry holds its webhooks back until it succeeds or gives up.

`queue_gear` queues a `fetch_gear` job per gear (one Strava call) after a Strava webhook event
brings an activity whose gear needs fetching, after an edit moves an activity between gear
(both pairs' distances change on Strava), and when a user asks for a refresh
(`gear.queue_refresh`: the Gear and Integrations pages' buttons, `POST /gear/refresh`).

`backfill_details` queues details jobs for older activities ("the last N"), spaced out so they
leave most of Strava's rate limit to syncs.
"""

import contextlib
import json
import uuid
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import structlog
from redis import Redis
from redis.exceptions import LockError, LockNotOwnedError, RedisError, WatchError
from rq import Queue, RateLimit, Retry, get_current_job
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus
from rq.registry import ScheduledJobRegistry
from sqlmodel import Session, col, select

from app.core import counters
from app.core import time as server_time
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import Device, StravaActivity, User
from app.models.device import SampleKind
from app.services import apns, conditions, push, server_settings, strava, strava_metrics, webhooks
from app.worker.queue import (
    ACTIVE_STATUSES,
    LOCK_TIMEOUT_S,
    LOCK_WAIT_S,
    Enqueued,
    active_ids,
    claim_pending,
    enqueue,
    enqueue_unless_active,
    get_queue,
)

log = structlog.get_logger(__name__)

# Each source's jobs run one at a time across all users: politer to free services, and well
# inside AirNow's hourly request limit.
NWS_LIMIT = RateLimit("nws", 1)
AIRNOW_LIMIT = RateLimit("airnow", 1)
OPEN_METEO_LIMIT = RateLimit("open-meteo", 1)
# When a source fails (it's down, or answers 5xx), try again later.
RETRY = Retry(max=3, interval=[60, 600, 3600])
# Webhook deliveries: a few at once across all users, so one slow receiver can't hold up the
# rest for long; a failed one (no answer, or not 2xx) tries again over about 7 hours.
WEBHOOK_LIMIT = RateLimit("webhooks", 4)
WEBHOOK_RETRY = Retry(max=4, interval=[60, 600, 3600, 6 * 3600])
# Push notifications (APNs): a few at once across all users; when APNs can't be reached, try
# again over about an hour (the notification expires after a day anyway).
PUSH_LIMIT = RateLimit("apns", 4)
PUSH_RETRY = Retry(max=3, interval=[60, 300, 1800])
# Full details: one Strava call each, one at a time across all users. Strava's limits reset
# every 15 minutes (and daily), so a job that finds them used up tries again after 15 minutes,
# then 30, then an hour; webhooks waiting for it go without details after that.
DETAILS_LIMIT = RateLimit("strava-details", 1)
DETAILS_RETRY = Retry(max=3, interval=[15 * 60, 30 * 60, 60 * 60])
# After a rate-limited answer, details jobs don't ask Strava for this long (they fail and
# retry instead), so a backfill doesn't keep spending requests on refusals.
DETAILS_PAUSE_KEY = "strava:details:paused"
DETAILS_PAUSE_S = 15 * 60
# Details jobs for older activities (backfills, the API's details-job, retried ones) start one
# every DETAILS_SPACING_S seconds (45 per 15 minutes, across all users; Strava allows about 100
# reads per 15 minutes for the whole app), at most STRAVA_DETAILS_PER_DAY a UTC day (Strava's
# daily limit resets at midnight UTC), and never more than DETAILS_HORIZON_S ahead, so
# pressing again and again can't book days of them. A backfill queues at most BACKFILL_MAX.
DETAILS_SPACING_S = 20
DETAILS_HORIZON_S = 2 * 86400
DETAILS_NEXT_KEY = "strava:details:next_at"
DETAILS_PER_DAY_KEY = "strava:details:per-day"  # a hash: UTC date -> slots given out
BACKFILL_MAX = 100
# A backfill reads candidates this many at a time, until it has enough without a job pending.
BACKFILL_PAGE = 500


def counter_redis() -> Redis:
    """The Redis that jobs add their counts to (app/core/counters.py): the queue's."""
    return get_queue().connection


def _counted(kind: str, run: Callable[[], str]) -> str:
    """Run a follow-up job's work and count its result in the kind's counter
    (`counters.FOLLOWUP_COUNTERS`): what it returns, or why it raised. Every run counts,
    retries included."""
    redis: Redis = get_queue().connection
    try:
        result = run()
    except DetailsPausedError:
        counters.add_followup(redis, kind, "paused")
        raise
    except strava.DetailsRateLimitedError:
        counters.add_followup(redis, kind, "rate_limited")
        raise
    except webhooks.DeliveryError:  # sent, and the receiver failed it
        counters.add_followup(redis, kind, "failed")
        raise
    except apns.ApnsUnavailableError:  # APNs couldn't take it now: retried
        counters.add_followup(redis, kind, "unavailable")
        raise
    except Exception:
        counters.add_followup(redis, kind, "error")
        raise
    counters.add_followup(redis, kind, result)
    return result


def _lookup(kind: conditions.Lookup, activity_id: str) -> str:
    """A lookup job's work, counted under its kind. One that skipped (the source wasn't asked:
    turned off before it ran) removes its "asked" mark, so "Look up missing" may ask again."""

    def run() -> str:
        with sync_session() as session:
            result = LOOKUP_FUNCTIONS[kind](session, uuid.UUID(activity_id))
        if result == "skipped" and kind in HISTORY_OF:
            counter_redis().delete(history_tried_key(uuid.UUID(activity_id), kind))
        return result

    return _counted(kind.value, run)


def fetch_weather(activity_id: str) -> str:
    return _lookup(conditions.Lookup.weather, activity_id)


def fetch_air_quality(activity_id: str) -> str:
    return _lookup(conditions.Lookup.air_quality, activity_id)


def fetch_open_meteo_weather(activity_id: str) -> str:
    return _lookup(conditions.Lookup.open_meteo_weather, activity_id)


def fetch_open_meteo_air_quality(activity_id: str) -> str:
    return _lookup(conditions.Lookup.open_meteo_air_quality, activity_id)


LOOKUP_FUNCTIONS: dict[conditions.Lookup, Callable[[Session, uuid.UUID], str]] = {
    conditions.Lookup.weather: conditions.fetch_weather,
    conditions.Lookup.air_quality: conditions.fetch_air_quality,
    conditions.Lookup.open_meteo_weather: conditions.fetch_open_meteo_weather,
    conditions.Lookup.open_meteo_air_quality: conditions.fetch_open_meteo_air_quality,
}


class DetailsPausedError(Exception):
    """Strava rate-limited a details job a moment ago; this one waits for its retry."""


def pause_details(redis: Redis) -> None:
    """Strava's rate limit is used up: details jobs don't ask it for DETAILS_PAUSE_S."""
    redis.set(DETAILS_PAUSE_KEY, "1", ex=DETAILS_PAUSE_S)


def strava_reads_low(redis: Redis, now: datetime | None = None) -> bool:
    """Whether Strava's own count of today's reads (UTC), as of its last answer to anyone, is
    within STRAVA_DETAILS_READ_MARGIN of its daily read limit. False until Strava has answered
    today (strava_metrics.rate_limits reads an earlier day's use as 0). Raises RedisError if
    Redis can't be read."""
    margin = get_settings().strava_details_read_margin
    for limit in strava_metrics.rate_limits(redis, now):
        if limit.scope == "read" and limit.window == "daily":
            return limit.used >= limit.limit - margin
    return False


def fetch_details(activity_id: str, only_missing: bool = True, spaced: bool = False) -> str:
    """Fetch and store an activity's full details (strava.fetch_details). Raises, so RQ
    retries it, when Strava's rate limit is used up or Strava can't be asked. A job that took
    a start time (`spaced`: backfills, the trickle, details-job, retried ones) first checks
    Strava's daily reads (strava_reads_low), and when they're nearly used up moves to a start
    time after midnight UTC instead of asking (`deferred`)."""
    redis: Redis = get_queue().connection

    def run() -> str:
        if redis.exists(DETAILS_PAUSE_KEY):
            raise DetailsPausedError("Strava's rate limit was used up a moment ago")
        if spaced and strava_reads_low(redis):
            return _defer_details(uuid.UUID(activity_id), only_missing)
        with sync_session() as session:
            try:
                return strava.fetch_details(
                    session, uuid.UUID(activity_id), only_missing=only_missing
                )
            except strava.DetailsRateLimitedError:
                pause_details(redis)
                log.warning("strava.details_rate_limited", activity_id=activity_id)
                raise

    return _counted("details", run)


# Gear jobs (one per user and gear, fetching it from Strava): after a Strava webhook event,
# after an edit moves an activity between gear, and when a user asks (gear.queue_refresh).
# Each is one Strava call from the shared read quota, one at a time, and they wait while
# details jobs are paused (a rate limit).
GEAR_LIMIT = RateLimit("strava-gear", 1)
GEAR_RETRY = Retry(max=3, interval=[15 * 60, 30 * 60, 60 * 60])


def fetch_gear(user_id: str, gear_id: str) -> str:
    """Fetch and store one of the user's gear (strava.fetch_one_gear). Raises, so RQ retries
    it, when Strava's rate limit is used up or Strava can't be asked."""
    redis: Redis = get_queue().connection

    def run() -> str:
        if redis.exists(DETAILS_PAUSE_KEY):
            raise DetailsPausedError("Strava's rate limit was used up a moment ago")
        with sync_session() as session:
            try:
                return strava.fetch_one_gear(session, uuid.UUID(user_id), gear_id)
            except strava.DetailsRateLimitedError:
                pause_details(redis)
                log.warning("strava.gear_rate_limited")
                raise

    return _counted("gear", run)


def gear_job_id(user_id: uuid.UUID, gear_id: str) -> str:
    return f"gear-{user_id}-{gear_id}"


def queue_gear(user_id: uuid.UUID, gear_ids: Collection[str], queue: Queue | None = None) -> int:
    """Queue a gear job for each of these gear ids, unless one is waiting to run already (it
    hasn't asked Strava yet, so it gets the newest). One that's running may have asked already,
    so a second id (`-again`) queues another after it: at most one waiting and one running per
    gear. Returns how many were queued."""
    queue = queue or get_queue()
    queued = 0
    for gear_id in sorted(set(gear_ids)):
        ids = (gear_job_id(user_id, gear_id), gear_job_id(user_id, gear_id) + "-again")
        jobs = Job.fetch_many(list(ids), connection=queue.connection, serializer=queue.serializer)
        status = {j.id: j.get_status() for j in jobs if j is not None}
        if any(s in ACTIVE_STATUSES and s != JobStatus.STARTED for s in status.values()):
            continue  # one is waiting: it fetches what the newest change made
        free = [i for i in ids if status.get(i) not in ACTIVE_STATUSES]
        if not free:
            continue
        job = enqueue_unless_active(
            queue,
            free[0],
            fetch_gear,
            str(user_id),
            gear_id,
            user_id=user_id,
            rate_limit=GEAR_LIMIT,
            retry=GEAR_RETRY,
        )
        queued += job is not None
    return queued


def details_job_id(activity_id: uuid.UUID) -> str:
    return f"details-{activity_id}"


# queue_details' lock on an activity's two details ids, held only while it checks and queues.
DETAILS_LOCK = "terminator:details-lock:"


def details_job_ids(activity_id: uuid.UUID) -> tuple[str, str]:
    """Both ids an activity's details job can have: its usual one, and the one a job moves to
    when it waits for Strava's daily reads (_defer_details). The two take turns, so a running
    job can queue its successor; anything asking whether one is pending checks both."""
    usual = details_job_id(activity_id)
    return usual, f"{usual}-later"


def next_midnight(now: datetime | None = None) -> datetime:
    """The next midnight UTC, when Strava's daily limits start again."""
    day = (now or server_time.now()).astimezone(UTC).date()
    return datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC)


def _defer_details(activity_id: uuid.UUID, only_missing: bool) -> str:
    """Strava's daily reads are nearly used up: queue this details job again under its other
    id, at a start time after midnight UTC (from reserve_slots, so it's spaced and counted
    like any other), and return `deferred`. If none is free up to the horizon, raise
    DetailsPausedError, so RQ tries again later (DETAILS_RETRY)."""
    queue = get_queue()
    current = get_current_job()
    usual, later = details_job_ids(activity_id)
    job_id = usual if current is not None and current.id == later else later
    owner = current.meta.get("user_id") if current is not None else None
    slots = reserve_slots(queue.connection, 1, not_before=next_midnight().timestamp())
    if not slots:
        raise DetailsPausedError("Strava's daily reads are nearly used up, and no start is free")
    job = enqueue_unless_active(
        queue,
        job_id,
        fetch_details,
        str(activity_id),
        only_missing,
        True,
        user_id=owner,
        rate_limit=DETAILS_LIMIT,
        retry=DETAILS_RETRY,
        at=datetime.fromtimestamp(slots[0], UTC),
    )
    if job is None:  # one is pending under that id already (queued meanwhile): it stands
        release_slots(queue.connection, slots)
    log.info("strava.details_deferred", activity_id=str(activity_id))
    return "deferred"


def queue_details(
    queue: Queue,
    activity_id: uuid.UUID,
    user_id: uuid.UUID | None,
    *,
    only_missing: bool = True,
    at: datetime | None = None,
    job_id: str | None = None,
) -> bool:
    """Queue an activity's details job (skipped while one is pending under either of its ids),
    now or at `at`; one with a start time (`at`) checks Strava's daily reads when it runs
    (fetch_details' `spaced`). `job_id` (one of details_job_ids) takes over a failed job's id.
    Returns whether it was queued.

    The check of the other id and the enqueue happen under one lock per activity
    (DETAILS_LOCK), as enqueue_unless_active's own lock is per id: otherwise a retry under one
    id and a backfill under the other could both find none and both queue. (A job moving
    itself to its other id, _defer_details, needs none: it's running, so both refuse.)"""
    usual, later = details_job_ids(activity_id)
    job_id = job_id or usual
    lock = queue.connection.lock(
        f"{DETAILS_LOCK}{activity_id}", timeout=LOCK_TIMEOUT_S, blocking_timeout=LOCK_WAIT_S
    )
    if not lock.acquire():
        raise LockError(f"Couldn't lock {activity_id}'s details jobs to queue one")
    try:
        if active_ids(queue, [i for i in (usual, later) if i != job_id]):
            return False
        job = enqueue_unless_active(
            queue,
            job_id,
            fetch_details,
            str(activity_id),
            only_missing,
            at is not None,
            user_id=user_id,
            rate_limit=DETAILS_LIMIT,
            retry=DETAILS_RETRY,
            at=at,
        )
    finally:
        with contextlib.suppress(LockNotOwnedError):
            lock.release()
    return job is not None


class NoDetailsSlotError(Exception):
    """No start time left for a background details job: today's STRAVA_DETAILS_PER_DAY and
    the days up to DETAILS_HORIZON_S ahead are booked."""


def request_details(queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID) -> Enqueued:
    """Queue a details job for one of the user's activities (fetching again even if it has
    details), unless one is pending; either way, that job. It takes a start time like a
    backfill's (raises NoDetailsSlotError if none is left), so asking for many one by one
    can't use up Strava's limits either. The caller checks ownership."""
    connection, serializer = queue.connection, queue.serializer
    if pending := active_ids(queue, list(details_job_ids(activity_id))):
        job = Job.fetch(min(pending), connection=connection, serializer=serializer)
        return Enqueued(job.id, job.get_status().value, created=False)
    slots = reserve_slots(connection, 1)
    if not slots:
        raise NoDetailsSlotError
    at = datetime.fromtimestamp(slots[0], UTC)
    created = queue_details(queue, activity_id, user_id, only_missing=False, at=at)
    if not created:  # one was queued meanwhile (a double submit): that one stands
        release_slots(connection, slots)
    pending = active_ids(queue, list(details_job_ids(activity_id)))
    job = Job.fetch(
        min(pending or {details_job_id(activity_id)}), connection=connection, serializer=serializer
    )
    return Enqueued(job.id, job.get_status().value, created=created)


@dataclass(frozen=True)
class DetailsPending:
    at: datetime | None  # when it's due to start, if it's waiting for a time (or a retry)


def details_pending(queue: Queue, activity_id: uuid.UUID) -> DetailsPending | None:
    """The activity's details job, if one is pending, and when it's due if it's scheduled."""
    pending = active_ids(queue, list(details_job_ids(activity_id)))
    if not pending:
        return None
    job_id = min(pending)
    try:
        registry = ScheduledJobRegistry(queue=queue)  # type: ignore[no-untyped-call]
        at = registry.get_scheduled_time(job_id)
    except NoSuchJobError:
        at = None
    return DetailsPending(at=at)


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).date().isoformat()


def reserve_slots(
    redis: Redis,
    count: int,
    now: float | None = None,
    *,
    not_before: float | None = None,
    per_day: int | None = None,
    today_only: bool = False,
) -> list[float]:
    """Reserve up to `count` start times (Unix times) for details jobs: DETAILS_SPACING_S
    apart and after any already given out (to anyone), now (or `not_before`) at the earliest,
    at most STRAVA_DETAILS_PER_DAY in a UTC day (a full day's go to the next midnight), and
    none more than DETAILS_HORIZON_S ahead (with `today_only`, none after today, UTC). A smaller
    `per_day` (the trickle's share) stops where a day's count, everyone's included, reaches
    it. Returns them, oldest first: fewer than `count`, or none, when the horizon is reached."""
    if per_day is None:
        per_day = get_settings().strava_details_per_day
    for _ in range(10):
        with redis.pipeline() as pipe:
            try:
                pipe.watch(DETAILS_NEXT_KEY, DETAILS_PER_DAY_KEY)  # type: ignore[no-untyped-call]
                current = server_time.now().timestamp() if now is None else now
                limit = current + DETAILS_HORIZON_S
                if today_only:
                    tomorrow = next_midnight(datetime.fromtimestamp(current, UTC)).timestamp()
                    limit = min(limit, tomorrow)
                held = pipe.get(DETAILS_NEXT_KEY)
                t = max(current, float(held or 0), not_before or 0)
                used: dict[str, int] = {}
                slots: list[float] = []
                while len(slots) < count:
                    if t > limit or (today_only and t >= limit):
                        break
                    day = _day(t)
                    if day not in used:
                        used[day] = int(pipe.hget(DETAILS_PER_DAY_KEY, day) or 0)
                    if used[day] >= per_day:  # the rest of this day is booked: next midnight
                        midnight = datetime.fromisoformat(day).replace(tzinfo=UTC)
                        t = (midnight + timedelta(days=1)).timestamp()
                        continue
                    slots.append(t)
                    used[day] += 1
                    t += DETAILS_SPACING_S
                if not slots:
                    pipe.unwatch()
                    return []
                end = slots[-1] + DETAILS_SPACING_S
                today = _day(current)
                keys = pipe.hkeys(DETAILS_PER_DAY_KEY)
                days = [d.decode() if isinstance(d, bytes) else d for d in keys]
                old = [d for d in days if d < today]
                pipe.multi()
                # Kept a while past the last slot; once it has passed, the next starts now.
                pipe.set(DETAILS_NEXT_KEY, repr(end), ex=int(end - current) + 3600)
                for day, n in used.items():
                    pipe.hset(DETAILS_PER_DAY_KEY, day, n)
                if old:  # past days, done with
                    pipe.hdel(DETAILS_PER_DAY_KEY, *old)
                pipe.expire(DETAILS_PER_DAY_KEY, DETAILS_HORIZON_S + 2 * 86400)
                pipe.execute()
                return slots
            except WatchError:
                continue
    raise RuntimeError("could not reserve details slots")


def release_slots(redis: Redis, slots: list[float]) -> None:
    """Give back slots no job was queued in (one appeared meanwhile): their days' counts go
    down again. The times themselves stay skipped, which only leaves a short gap."""
    if not slots:
        return
    with redis.pipeline() as pipe:
        for t in slots:
            pipe.hincrby(DETAILS_PER_DAY_KEY, _day(t), -1)
        pipe.execute()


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
    return _backfill(uuid.UUID(user_id) if user_id else None, count, in_turn=False, by="backfill")


@dataclass
class Progress:
    """How far a backfill got, readable if it raises partway: how many details jobs it queued,
    and whether it raised while queueing one (that job may have been stored anyway)."""

    queued: int = 0
    queueing: bool = False


def _backfill(
    owner_id: uuid.UUID | None,
    count: int,
    *,
    in_turn: bool,
    by: str,
    progress: Progress | None = None,
    per_day: int | None = None,
    today_only: bool = False,
) -> dict[str, int]:
    """Queue details jobs for up to `count` activities without full details, chosen from
    the database, spaced out by reserve_slots (with its `per_day` and `today_only`). `by`
    (backfill, trickle) labels its counts."""
    queue = get_queue()
    progress = progress or Progress()
    user_id = str(owner_id) if owner_id else None
    chosen: list[tuple[uuid.UUID, uuid.UUID]] = []
    offset = 0
    with sync_session() as session:
        while len(chosen) < count:
            page = strava.missing_details(
                session, owner_id, limit=BACKFILL_PAGE, offset=offset, in_turn=in_turn
            )
            pending = active_ids(queue, [i for a, _ in page for i in details_job_ids(a)])
            chosen += [(a, u) for a, u in page if not pending.intersection(details_job_ids(a))]
            if len(page) < BACKFILL_PAGE:
                break
            offset += BACKFILL_PAGE
    chosen = chosen[:count]
    slots = (
        reserve_slots(queue.connection, len(chosen), per_day=per_day, today_only=today_only)
        if chosen
        else []
    )
    # Fewer slots than chosen: the days up to DETAILS_HORIZON_S are booked.
    booked = len(chosen) - len(slots)
    queued, unused, done = 0, [], 0
    try:
        for (activity_id, owner), t in zip(chosen, slots, strict=False):
            progress.queueing = True
            if queue_details(queue, activity_id, owner, at=datetime.fromtimestamp(t, UTC)):
                queued += 1
                progress.queued = queued
            else:  # one was queued for it meanwhile
                unused.append(t)
            progress.queueing = False
            done += 1
    finally:
        # Unused start times go back, and so, if queueing failed partway, do the ones after
        # it. Not the failed one's: its job may have been stored before the error (a Redis
        # timeout), and a running job must count towards the day. At worst one goes unused.
        release_slots(queue.connection, unused + slots[done + 1 :])
        # Counted even if queueing failed partway: what was queued, and what found no slot.
        counters.add(queue.connection, counters.DETAILS_QUEUED, queued, by=by)
        counters.add(queue.connection, counters.DETAILS_NO_SLOT, booked, by=by)
    log.info(
        "strava.details_backfill_queued",
        user_id=user_id,
        wanted=count,
        queued=queued,
        no_slot=booked,
    )
    return {"queued": queued, "no_slot": booked}


# The nightly trickle (server setting DETAILS_PER_NIGHT, 0 = off): after TRICKLE_HOUR in the
# server's TIMEZONE, the first worker maintenance run (every minute, idle or busy) queues one
# `trickle_details` job a day; a Redis key per local date makes sure it's only once, however
# many workers there are. It takes users in turn, at most TRICKLE_MAX activities, and its jobs
# keep to the same spacing as any backfill, within its share of STRAVA_DETAILS_PER_DAY
# (trickle_per_day) and the UTC day it runs in: start times are handed out one after another,
# so booking later days would put people's own backfills behind it; the rest of the day is
# theirs, and what doesn't fit is left for the next night.
TRICKLE_HOUR = 3
TRICKLE_MAX = 1000


def trickle_per_day() -> int:
    """How much of a day's STRAVA_DETAILS_PER_DAY the trickle may take, everyone's start times
    included: STRAVA_DETAILS_TRICKLE_PERCENT of it, rounded down."""
    settings = get_settings()
    return settings.strava_details_per_day * settings.strava_details_trickle_percent // 100


def trickle_key(day: str) -> str:
    return f"strava:details-trickle:{day}"


def trickle_tally_key(day: str) -> str:
    """How much of that night's number its trickle has claimed, over all its runs."""
    return f"strava:details-trickle:{day}:claimed"


def maybe_start_trickle(queue: Queue, now: datetime | None = None) -> bool:
    """From worker maintenance: queue today's trickle, if it's on, past TRICKLE_HOUR, and not
    queued yet today. Returns whether it queued it. Cheap when there's nothing to do (one Redis
    read; the setting is read only until today's has been queued)."""
    local = (now or server_time.now()).astimezone(get_settings().timezone)
    if local.hour < TRICKLE_HOUR:
        return False
    key = trickle_key(local.date().isoformat())
    redis: Redis = queue.connection
    if redis.exists(key):
        return False
    with sync_session() as session:
        per_night = server_settings.details_per_night(session)
    if per_night <= 0:
        return False
    if not redis.set(key, "1", nx=True, ex=3 * 86400):  # another worker just did
        return False
    try:
        enqueue(queue, trickle_details, local.date().isoformat(), retry=RETRY)
    except Exception:
        redis.delete(key)  # not queued: the next maintenance run tries again
        raise
    counters.add(redis, counters.TRICKLE_STARTED)
    log.info("strava.details_trickle_started", day=local.date().isoformat(), per_night=per_night)
    return True


def claim_trickle(redis: Redis, tally: str, per_night: int) -> int:
    """Claim what's left of the night's number (per_night less what `tally` says is claimed),
    in one transaction: nothing is added that has to be given back. Returns the claim."""
    for _ in range(10):
        with redis.pipeline() as pipe:
            try:
                pipe.watch(tally)  # type: ignore[no-untyped-call]
                claim = max(0, per_night - int(pipe.get(tally) or 0))
                if claim == 0:
                    pipe.unwatch()
                    return 0
                pipe.multi()
                pipe.incrby(tally, claim)
                pipe.expire(tally, 3 * 86400)
                pipe.execute()
                return claim
            except WatchError:
                continue  # another run claimed meanwhile: read again
    return 0  # contended ten times over: leave it to the next run


def trickle_details(day: str | None = None) -> dict[str, int]:
    """The night of `day` (local date; today's in the server's TIMEZONE if not given, as for
    a job queued by a version that didn't pass it): full details for DETAILS_PER_NIGHT older
    activities (read now, so turning it off stops one not yet started), users taking turns.

    It claims what's left of the night's number before queueing anything (claim_trickle, one
    Redis transaction), so runs that overlap (a lost start key) can't claim more than that
    between them, and gives back what it didn't queue when it ends, even by an error, so a
    retry queues the rest. If it can't give it back (the worker killed, Redis down just then),
    that night queues fewer, never more."""
    with sync_session() as session:
        # Never more than its share of the day: the rest would never find a start time, and
        # count as no_slot (an alert) every night.
        per_night = min(server_settings.details_per_night(session), TRICKLE_MAX, trickle_per_day())
    if per_night <= 0:
        return {"queued": 0, "no_slot": 0}
    if day is None:
        day = server_time.now().astimezone(get_settings().timezone).date().isoformat()
    tally = trickle_tally_key(day)
    redis: Redis = get_queue().connection
    claim = claim_trickle(redis, tally, per_night)
    if claim == 0:
        return {"queued": 0, "no_slot": 0}
    progress = Progress()
    try:
        return _backfill(
            None,
            claim,
            in_turn=True,
            by="trickle",
            progress=progress,
            per_day=trickle_per_day(),
            today_only=True,
        )
    finally:
        # After an error while queueing a job, that one counts as used too: it may have been
        # stored before the error (as _backfill keeps its start time), and a retry mustn't
        # queue one more than the night's number. An error before queueing keeps nothing.
        used = min(claim, progress.queued + progress.queueing)
        if used < claim:
            redis.decrby(tally, claim - used)


@dataclass(frozen=True)
class DetailsState:
    """Where full details jobs stand, for /metrics."""

    paused: bool  # Strava rate-limited one a moment ago (DETAILS_PAUSE_KEY)
    slots_today: int  # start times given out for today (UTC), of STRAVA_DETAILS_PER_DAY
    trickle_claimed: int  # of today's night (local date), of details_per_night


def details_state(redis: Redis, now: datetime | None = None) -> DetailsState:
    """Read DetailsState from Redis (three reads). Raises RedisError if it can't."""
    now = now or server_time.now()
    day = now.astimezone(get_settings().timezone).date().isoformat()
    with redis.pipeline(transaction=False) as pipe:
        pipe.exists(DETAILS_PAUSE_KEY)
        pipe.hget(DETAILS_PER_DAY_KEY, _day(now.timestamp()))
        pipe.get(trickle_tally_key(day))
        paused, slots, claimed = pipe.execute()
    return DetailsState(bool(paused), int(slots or 0), int(claimed or 0))


def send_webhook(webhook_id: str, event: str, delivery_id: str, activity_id: str | None) -> str:
    job = get_current_job()

    def run() -> str:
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

    return _counted("webhook", run)


def send_push(activity_id: str, asked: bool = False) -> str:
    """A new activity's notification to its owner's phones (push.notify_new_activity), or with
    `asked` one its owner asked for again (`queue_push_again`)."""
    redis: Redis = get_queue().connection

    def run() -> str:
        with sync_session() as session:
            return push.notify_new_activity(session, redis, uuid.UUID(activity_id), asked=asked)

    return _counted("push", run)


def send_test_push(user_id: str, device_id: str, kind: str | None = None) -> str:
    """A test notification to one of the user's devices, or with a `kind` (run, workout, yoga)
    a sample of a real activity's (push.send_test)."""
    redis: Redis = get_queue().connection

    def run() -> str:
        with sync_session() as session:
            return push.send_test(
                session,
                redis,
                uuid.UUID(user_id),
                uuid.UUID(device_id),
                SampleKind(kind) if kind else None,
            )

    return _counted("push_test", run)


def push_job_id(activity_id: uuid.UUID) -> str:
    return f"push-{activity_id}"


def queue_push(
    queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID, after: list[str] | None = None
) -> bool:
    """Queue a new activity's notification (one id per activity, skipped while one is
    pending), after the jobs in `after` however they end: its details job, which brings the
    device (for Garmin's attribution). Returns whether it was queued."""
    job = enqueue_unless_active(
        queue,
        push_job_id(activity_id),
        send_push,
        str(activity_id),
        user_id=user_id,
        rate_limit=PUSH_LIMIT,
        retry=PUSH_RETRY,
        after=after,
    )
    return job is not None


def send_stretch_reminder(activity_id: str, waited: bool = False) -> str:
    """A run's post-run stretch reminder (push.remind_stretch), queued for when it's due. If
    the run's details job is still queued or running then (the details name the device, for
    Garmin's attribution), it hands over to one that waits for it (`waiting`): RQ's scheduler
    queues a scheduled job without its dependencies, so this one can't wait itself."""
    queue = get_queue()
    redis: Redis = queue.connection

    def run() -> str:
        run_id = uuid.UUID(activity_id)
        details = active_ids(queue, list(details_job_ids(run_id)))  # either id: it may have moved
        if not waited and details:
            current = get_current_job()
            owner = current.meta.get("user_id") if current is not None else None
            enqueue_unless_active(
                queue,
                stretch_after_details_job_id(run_id),
                send_stretch_reminder,
                activity_id,
                True,
                user_id=owner,
                rate_limit=PUSH_LIMIT,
                retry=PUSH_RETRY,
                after=sorted(details),
            )
            return "waiting"
        with sync_session() as session:
            return push.remind_stretch(session, redis, run_id)

    return _counted("stretch", run)


def stretch_job_id(activity_id: uuid.UUID) -> str:
    return f"push-stretch-{activity_id}"


def stretch_after_details_job_id(activity_id: uuid.UUID) -> str:
    return f"push-stretch-{activity_id}-details"


def queue_stretch_reminder(
    queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID, at: datetime | None
) -> bool:
    """Queue a run's stretch reminder (one id per run, skipped while one is pending), for `at`
    (`push.stretch_reminder_at`), or now if that has passed or is None. Returns whether it was
    queued."""
    when = at if at is not None and at > server_time.now() else None
    job = enqueue_unless_active(
        queue,
        stretch_job_id(activity_id),
        send_stretch_reminder,
        str(activity_id),
        user_id=user_id,
        rate_limit=PUSH_LIMIT,
        retry=PUSH_RETRY,
        at=when,
    )
    return job is not None


def push_again_job_id(activity_id: uuid.UUID) -> str:
    return f"push-again-{activity_id}"


def queue_push_again(queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID) -> Enqueued:
    """Queue an activity's notifications again, as its owner asked (`push.resend_refusal`
    first), unless that's still pending: its own job id, so a new activity's job waiting for
    its details doesn't swallow it, and asking twice sends once."""
    job_id = push_again_job_id(activity_id)
    created = (
        enqueue_unless_active(
            queue,
            job_id,
            send_push,
            str(activity_id),
            True,
            user_id=user_id,
            rate_limit=PUSH_LIMIT,
            retry=PUSH_RETRY,
        )
        is not None
    )
    job = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    return Enqueued(job.id, job.get_status().value, created=created)


def push_test_job_id(device_id: uuid.UUID) -> str:
    return f"push-test-{device_id}"


def queue_test_push(
    queue: Queue,
    user_id: uuid.UUID,
    device_id: uuid.UUID,
    kind: SampleKind | None = None,
) -> Enqueued:
    """Queue a test notification (or with a `kind`, a sample) to a device, unless a test or a
    sample for it is still pending: one at a time per device, under one job id, so the last
    one's answer shows beside the phone on Admin."""
    job_id = push_test_job_id(device_id)
    created = (
        enqueue_unless_active(
            queue,
            job_id,
            send_test_push,
            str(user_id),
            str(device_id),
            kind.value if kind else None,
            user_id=user_id,
            rate_limit=PUSH_LIMIT,
            retry=PUSH_RETRY,
        )
        is not None
    )
    job = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    return Enqueued(job.id, job.get_status().value, created=created)


def apns_check_job_id(sandbox: bool) -> str:
    return f"apns-check-{'sandbox' if sandbox else 'production'}"


def check_apns(sandbox: bool) -> str:
    """Whether Apple takes the APNs settings, without a phone (`apns.check`, from Admin > Push
    notifications): `accepted`, or `auth_failed` (the key refused) or `refused` (the
    notification refused), with Apple's reason in the job's meta; `off` if they aren't set.
    Uses the worker's provider token, so it doesn't renew one too soon. Not retried: whoever
    asked wants the answer now, and `unavailable` (raised) says to ask again."""
    redis: Redis = get_queue().connection

    def run() -> str:
        if not apns.configured():
            return "off"
        with apns.new_client() as client:
            answer = apns.check(client, redis, sandbox=sandbox)
        job = get_current_job()
        if job is not None and answer.reason:
            job.meta["reason"] = answer.reason  # one of Apple's fixed words
            job.save_meta()  # type: ignore[no-untyped-call]
        if answer.result in (apns.Result.unregistered, apns.Result.sent):
            return "accepted"  # BadDeviceToken: the key was taken, the made-up phone not
        return answer.result.value

    return _counted("apns_check", run)


def queue_apns_check(queue: Queue, user_id: uuid.UUID, sandbox: bool) -> Enqueued:
    """Queue a check of the APNs key against production (or the sandbox), unless one is still
    pending."""
    job_id = apns_check_job_id(sandbox)
    created = (
        enqueue_unless_active(
            queue, job_id, check_apns, sandbox, user_id=user_id, rate_limit=PUSH_LIMIT
        )
        is not None
    )
    job = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    return Enqueued(job.id, job.get_status().value, created=created)


def queue_test_pushes(
    queue: Queue, devices: list[Device], kind: SampleKind | None = None
) -> list[Enqueued]:
    """A superuser's test notification (or sample) to each of `devices` (Admin > Push
    notifications): one job per device, as from the app, sent as their owners'
    (`queue_test_push`); a sample is of each owner's own activity."""
    return [queue_test_push(queue, device.user_id, device.id, kind) for device in devices]


def new_activities(user_id: uuid.UUID, activity_ids: list[uuid.UUID]) -> None:
    log.info("activities.new", user_id=str(user_id), count=len(activity_ids))
    if not activity_ids:
        return
    counters.add(get_queue().connection, counters.ACTIVITIES_NEW, len(activity_ids))
    with sync_session() as session:
        user = session.get(User, user_id)
        if user is None:
            return
        hooks = webhooks.ids_for(session, user_id) if webhooks.enabled(session) else []
        notify = user.notify_new_activities and user.is_active and push.enabled(session)
        kinds: frozenset[conditions.Lookup] = frozenset()
        if conditions.any_configured():
            kinds = conditions.wanted(conditions.switches(session), user)
        now = server_time.now()
        found = session.exec(select(StravaActivity).where(col(StravaActivity.id).in_(activity_ids)))
        rows = [a for a in found if conditions.recent(a, now)]
        recent = [a.id for a in rows]
        outdoors = {a.id for a in rows if conditions.outdoors_and_recent(a, now)}
        # Not for a deactivated user: Strava's limits are shared.
        no_details = {a.id for a in rows if strava.needs_details(a) and user.is_active}
        # Of a sport that gets one, of a kind the user left on; the job decides whether
        # anything's missing (and checks the kinds again).
        notified = {
            a.id
            for a in rows
            if notify and (sport := push.sport_for(a.sport_type)) and push.wants_sport(user, sport)
        }
        # A run's stretch reminder, for later (the job checks again whether there's a stretch
        # by then), unless its window has already passed.
        stretch_at: dict[uuid.UUID, datetime | None] = {
            a.id: push.stretch_reminder_at(user, a)
            for a in rows
            if notify
            and push.wants(user, push.Category.run_stretch)
            and push.sport_for(a.sport_type) is push.Sport.run
            and (deadline := push.stretch_deadline(user, a)) is not None
            and deadline > now
        }
    if not recent:
        return
    queue = get_queue()
    looked_up = 0
    for activity_id in recent:
        pending: list[str] = []
        if activity_id in no_details:
            queue_details(queue, activity_id, user_id)
            # Whichever of its ids is pending: one may have moved to its other id (deferred).
            pending += sorted(active_ids(queue, list(details_job_ids(activity_id))))
        if activity_id in notified:
            # After its details (the device, for Garmin's attribution), not its lookups.
            queue_push(queue, activity_id, user_id, after=list(pending))
        if activity_id in stretch_at:
            queue_stretch_reminder(queue, activity_id, user_id, stretch_at[activity_id])
        if activity_id in outdoors and kinds:
            _, lookups = queue_lookups(queue, activity_id, user_id, kinds)
            pending += lookups
            looked_up += 1
        for hook in hooks:
            queue_webhook(queue, hook, user_id, activity_id, after=pending)
    if no_details:
        log.info("strava.details_queued", user_id=str(user_id), count=len(no_details))
    if looked_up:
        log.info("conditions.queued", user_id=str(user_id), count=looked_up)
    if notified:
        log.info("push.queued", user_id=str(user_id), count=len(notified))
    if stretch_at:
        log.info("push.stretch_queued", user_id=str(user_id), count=len(stretch_at))
    if hooks and recent:
        log.info(
            "webhooks.queued", user_id=str(user_id), activities=len(recent), webhooks=len(hooks)
        )


def lookup_job_id(kind: conditions.Lookup, activity_id: uuid.UUID) -> str:
    return {
        conditions.Lookup.weather: f"weather-{activity_id}",
        conditions.Lookup.air_quality: f"air-quality-{activity_id}",
        conditions.Lookup.open_meteo_weather: f"weather-open-meteo-{activity_id}",
        conditions.Lookup.open_meteo_air_quality: f"air-quality-open-meteo-{activity_id}",
    }[kind]


def queue_lookups(
    queue: Queue, activity_id: uuid.UUID, user_id: uuid.UUID, kinds: Iterable[conditions.Lookup]
) -> tuple[int, list[str]]:
    """Queue an activity's lookups (one job per kind, id per activity, skipped while one is
    already pending). Returns how many were queued, and the ids of its lookups now pending,
    new or not, for webhooks to wait for."""
    jobs = {
        conditions.Lookup.weather: (fetch_weather, NWS_LIMIT),
        conditions.Lookup.air_quality: (fetch_air_quality, AIRNOW_LIMIT),
        conditions.Lookup.open_meteo_weather: (fetch_open_meteo_weather, OPEN_METEO_LIMIT),
        conditions.Lookup.open_meteo_air_quality: (
            fetch_open_meteo_air_quality,
            OPEN_METEO_LIMIT,
        ),
    }
    queued, pending = 0, []
    for kind in sorted(set(kinds)):  # the same order every time
        func, limit = jobs[kind]
        job_id = lookup_job_id(kind, activity_id)
        job = enqueue_unless_active(
            queue, job_id, func, str(activity_id), user_id=user_id, rate_limit=limit, retry=RETRY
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


@dataclass(frozen=True)
class History:
    """One source's lookups for older activities ("Look up missing" with its *_HISTORY
    setting): an hourly number of its own, claimed in Redis, and its own counter."""

    name: str  # in its Redis keys
    per_hour: Callable[[], int]
    counter: counters.Counter


AIRNOW_HISTORY = History(
    "air-history", lambda: get_settings().airnow_history_per_hour, counters.AIR_QUALITY_HISTORY
)
OPEN_METEO_HISTORY = History(
    "open-meteo-history",
    lambda: get_settings().open_meteo_history_per_hour,
    counters.OPEN_METEO_HISTORY,
)
HISTORY_OF = {
    conditions.Lookup.air_quality: AIRNOW_HISTORY,
    conditions.Lookup.open_meteo_weather: OPEN_METEO_HISTORY,
    conditions.Lookup.open_meteo_air_quality: OPEN_METEO_HISTORY,
}


def history_key(now: datetime, history: History = AIRNOW_HISTORY) -> str:
    """How many older activities' lookups of this source this UTC hour has claimed, over
    every "Look up missing"."""
    return f"conditions:{history.name}:{now.astimezone(UTC):%Y-%m-%dT%H}"


def claim_history(redis: Redis, key: str, per_hour: int, wanted: int) -> int:
    """Claim up to `wanted` of what's left of the hour's number, in one transaction (as
    claim_trickle does). Returns the claim."""
    for _ in range(10):
        with redis.pipeline() as pipe:
            try:
                pipe.watch(key)  # type: ignore[no-untyped-call]
                claim = min(wanted, max(0, per_hour - int(pipe.get(key) or 0)))
                if claim == 0:
                    pipe.unwatch()
                    return 0
                pipe.multi()
                pipe.incrby(key, claim)
                pipe.expire(key, 2 * 3600)
                pipe.execute()
                return claim
            except WatchError:
                continue  # another one claimed meanwhile: read again
    return 0  # contended ten times over: left for the next press


# An older activity's lookup (a *_HISTORY setting) is asked for once: one that found nothing
# (abroad, no monitor nearby, before a source's data starts) or failed for good stores no row,
# so it would come first again at every press, spending the hour's number on the same ones
# and keeping older ones waiting.
HISTORY_TRIED_TTL_S = 30 * 86400


def history_tried_key(
    activity_id: uuid.UUID, kind: conditions.Lookup = conditions.Lookup.air_quality
) -> str:
    prefix = {
        conditions.Lookup.air_quality: "air-history-tried",
        conditions.Lookup.open_meteo_weather: "open-meteo-weather-tried",
        conditions.Lookup.open_meteo_air_quality: "open-meteo-air-tried",
    }[kind]
    return f"conditions:{prefix}:{activity_id}"


def _tried(
    redis: Redis, lookups: list[tuple[uuid.UUID, conditions.Lookup]]
) -> set[tuple[uuid.UUID, conditions.Lookup]]:
    """Which of these older lookups were queued in the last HISTORY_TRIED_TTL_S (one Redis
    read per 500)."""
    tried: set[tuple[uuid.UUID, conditions.Lookup]] = set()
    for i in range(0, len(lookups), 500):
        batch = lookups[i : i + 500]
        values = redis.mget([history_tried_key(a, k) for a, k in batch])
        tried.update(lookup for lookup, v in zip(batch, values, strict=True) if v is not None)
    return tried


def lookup_missing(user_id: str | None = None) -> dict[str, int]:
    """Queue lookups for eligible activities missing one (see conditions.missing): each source
    on its own, so one with AirNow's air quality but not Open-Meteo's gets Open-Meteo's only.
    For one user or everyone. Reads our database only, never Strava; the lookups themselves
    are the usual jobs, with their rate limits and retries.

    Older activities' lookups (AIRNOW_HISTORY, OPEN_METEO_HISTORY) are queued newest first, at
    most that source's *_HISTORY_PER_HOUR an hour (UTC) across every run, claimed before
    queueing; the rest are `deferred`, for a later press. What it claimed but didn't queue (a
    lookup already pending) it gives back, even after an error. Each is queued once: one
    queued in the last HISTORY_TRIED_TTL_S (30 days) and still missing is left out
    (`tried_before`), unless its job skipped it without asking the source (the job removes
    the mark then); retrying its failed job by hand (Admin > Jobs) still works."""
    with sync_session() as session:
        found = conditions.missing(session, uuid.UUID(user_id) if user_id else None)
    queue = get_queue()
    redis: Redis = queue.connection
    asked: list[tuple[conditions.Lookup, uuid.UUID]] = []  # queued, or already pending
    # Asked about before (tried_before): still the user's to wait for if their job is pending
    # when the press is recorded (an earlier press's, or an overlapping one's, Admin's included).
    asked_before: list[tuple[conditions.Lookup, uuid.UUID]] = []
    tried = _tried(redis, [(m.activity_id, k) for m in found for k in sorted(m.older)])
    now = server_time.now()
    histories = (AIRNOW_HISTORY, OPEN_METEO_HISTORY)
    keys = {h: history_key(now, h) for h in histories}
    wanted = dict.fromkeys(histories, 0)
    for m in found:
        for kind in m.older:
            if (m.activity_id, kind) not in tried:
                wanted[HISTORY_OF[kind]] += 1
    claims = {
        h: claim_history(redis, keys[h], h.per_hour(), n) if n else 0 for h, n in wanted.items()
    }
    used = dict.fromkeys(histories, 0)
    deferred = dict.fromkeys(histories, 0)
    queued = raced = 0
    activities = set()
    try:
        for m in found:
            recent = m.kinds - m.older
            if recent:
                queued += queue_lookups(queue, m.activity_id, m.user_id, recent)[0]
                asked.extend((kind, m.activity_id) for kind in sorted(recent))
                activities.add(m.activity_id)
            for kind in sorted(m.older):
                if (m.activity_id, kind) in tried:
                    asked_before.append((kind, m.activity_id))
                    continue
                history = HISTORY_OF[kind]
                if used[history] >= claims[history]:
                    deferred[history] += 1  # the hour's number is used up
                    activities.add(m.activity_id)
                    continue
                mark = history_tried_key(m.activity_id, kind)
                # Marked as asked before queueing, atomically, so an overlapping run (yours
                # and Admin's for everyone) can't queue it again once this one's job finished.
                if not redis.set(mark, "1", nx=True, ex=HISTORY_TRIED_TTL_S):
                    raced += 1  # the other press is queueing it now: followed too
                    asked.append((kind, m.activity_id))
                    continue
                try:
                    n, _ = queue_lookups(queue, m.activity_id, m.user_id, [kind])
                except Exception:
                    redis.delete(mark)  # not queued: not asked
                    raise
                # Not queued (n == 0): its job is still pending, and will ask.
                queued += n
                asked.append((kind, m.activity_id))
                used[history] += n
                activities.add(m.activity_id)
    finally:
        for h in histories:
            if claims[h] > used[h]:  # already pending, or an error: not spent
                redis.decrby(keys[h], claims[h] - used[h])
        if user_id:  # a user's own press (not Admin's, for everyone): theirs to follow
            # What it queued, even if it failed partway (those lookups run all the same).
            try:
                _remember_press(queue, user_id, asked, asked_before, now)
            except RedisError:
                log.warning("conditions.press_not_remembered", user_id=user_id)
    for h in histories:
        counters.add(redis, h.counter, used[h], result="queued")
        counters.add(redis, h.counter, deferred[h], result="deferred")
    result = {
        "activities": len(activities),
        "queued": queued,
        "deferred": sum(deferred.values()),
        "tried_before": len(tried) + raced,
    }
    log.info("conditions.missing_queued", user_id=user_id, **result)
    return result


# --- Following a press (#127) ------------------------------------------------------------
#
# GET /activities/conditions/lookup-missing says where the lookups a user's last "Look up
# missing" queued have got to. The press stores them (kind and activity, which name the job:
# `lookup_job_id`) and when, for as long as jobs' results are kept; a newer press replaces them,
# carrying over those still pending, so "still looking up" counts every lookup it waits for.


def pressed_key(user_id: uuid.UUID | str) -> str:
    return f"conditions:pressed:{user_id}"


@dataclass(frozen=True)
class PressedLookup:
    kind: conditions.Lookup
    activity_id: uuid.UUID
    status: str  # its job's (RQ's, or rate_limited), or "gone" once Redis no longer has it


@dataclass(frozen=True)
class Press:
    at: datetime | None  # when its lookups were queued; None while the first is being queued
    lookups: list[PressedLookup]
    queueing: bool  # its lookup_missing job is still pending: more may come


def _pressed(queue: Queue, user_id: uuid.UUID | str) -> tuple[datetime | None, list[PressedLookup]]:
    raw = queue.connection.get(pressed_key(user_id))
    if raw is None:
        return None, []
    stored = json.loads(raw)
    pairs = [(conditions.Lookup(kind), uuid.UUID(activity)) for kind, activity in stored["lookups"]]
    ids = [lookup_job_id(kind, activity) for kind, activity in pairs]
    jobs = Job.fetch_many(ids, connection=queue.connection, serializer=queue.serializer)
    lookups = []
    for (kind, activity), job in zip(pairs, jobs, strict=True):
        state = job.get_status(refresh=False) if job is not None else None
        lookups.append(PressedLookup(kind, activity, state.value if state else "gone"))
    return datetime.fromisoformat(stored["at"]), lookups


# Still to run: RQ's active statuses, and `created` (saved, about to be queued).
_PENDING = {s.value for s in ACTIVE_STATUSES} | {JobStatus.CREATED.value}


def _remember_press(
    queue: Queue,
    user_id: str,
    asked: list[tuple[conditions.Lookup, uuid.UUID]],
    asked_before: list[tuple[conditions.Lookup, uuid.UUID]],
    at: datetime,
) -> None:
    """Store what this press asked for, with those asked before (`asked_before`) and the last
    press's lookups whose jobs are still pending now."""
    _, before = _pressed(queue, user_id)
    ids = [lookup_job_id(k, a) for k, a in asked_before]
    jobs = Job.fetch_many(ids, connection=queue.connection, serializer=queue.serializer)
    still = [
        pair
        for pair, job in zip(asked_before, jobs, strict=True)
        if job is not None and job.get_status(refresh=False).value in _PENDING
    ]
    carried = [(p.kind, p.activity_id) for p in before if p.status in _PENDING]
    pairs = list(dict.fromkeys([*asked, *still, *carried]))
    value = {"at": at.isoformat(), "lookups": [[k.value, str(a)] for k, a in pairs]}
    queue.connection.set(
        pressed_key(user_id), json.dumps(value), ex=get_settings().job_result_ttl_s
    )


def press(queue: Queue, user_id: uuid.UUID) -> Press | None:
    """The user's last "Look up missing" and its lookups' statuses, or None if there's none
    (never pressed, or longer ago than jobs' results are kept). Fetched in one go."""
    queueing = claim_pending(queue, missing_key(user_id))
    at, lookups = _pressed(queue, user_id)
    if at is None and not queueing:
        return None
    return Press(at, lookups, queueing)


# --- A sync finishing, and check-in reminders --------------------------------------------
#
# A sync the user started (Integrations' Sync, POST /strava/sync, linking Strava) passes
# `notify` to the sync job, which queues `send_sync_done` once it completes. Check-in reminders:
# worker maintenance queues `queue_check_in_reminders` once an hour (a Redis key per UTC hour,
# removed again if queueing fails), which queues a reminder for each user whose hour has come
# on their day, in their time zone (`push.check_in_due`), at most once a day each (a Redis
# claim per user and their date, removed again if queueing fails). Each job checks everything
# again when it runs.
CHECK_IN_KEY_TTL_S = 2 * 86400
# A sync's running count of new activities, kept across its attempts (a failed one's batches
# are stored, so its retry doesn't see them as new): longer than SYNC_RETRY's intervals.
SYNC_NEW_TTL_S = 86400


def sync_new_key(sync_job_id: str) -> str:
    return f"push:sync-new:{sync_job_id}"


def tally_new(redis: Redis, sync_job_id: str, count: int) -> None:
    """Add a batch's new activities to the sync's running count. Never raises: a count that
    couldn't be kept only makes the notification's number low."""
    key = sync_new_key(sync_job_id)
    try:
        pipe = redis.pipeline()
        pipe.incrby(key, count)
        pipe.expire(key, SYNC_NEW_TTL_S)
        pipe.execute()
    except RedisError:
        log.warning("push.sync_new_not_counted", job_id=sync_job_id)


def take_new(redis: Redis, sync_job_id: str, fallback: int) -> int:
    """The sync's new activities over all its attempts (removing the count), or `fallback`
    (this attempt's) if Redis can't say."""
    key = sync_new_key(sync_job_id)
    try:
        stored = redis.get(key)
        redis.delete(key)
    except RedisError:
        return fallback
    return max(int(stored), fallback) if stored is not None else fallback


def send_sync_done(user_id: str, full: bool, new: int) -> str:
    """A sync the user started finished (push.notify_sync_done), having found `new` new
    activities."""
    redis: Redis = get_queue().connection

    def run() -> str:
        with sync_session() as session:
            return push.notify_sync_done(session, redis, uuid.UUID(user_id), full, new)

    return _counted("sync_done", run)


def sync_done_job_id(sync_job_id: str) -> str:
    return f"push-sync-done-{sync_job_id}"


def queue_sync_done(
    queue: Queue, user_id: uuid.UUID | str, sync_job_id: str, full: bool, new: int
) -> bool:
    """Queue the notification that a sync the user started finished, one per sync (its job
    id), so a later sync's isn't lost behind an earlier one still waiting. Returns whether
    it was queued."""
    job = enqueue_unless_active(
        queue,
        sync_done_job_id(sync_job_id),
        send_sync_done,
        str(user_id),
        full,
        new,
        user_id=user_id,
        rate_limit=PUSH_LIMIT,
        retry=PUSH_RETRY,
    )
    return job is not None


def check_in_hour_key(hour: str) -> str:
    """The claim on an hour's look (`hour`: the UTC hour, 2026-12-07T18)."""
    return f"push:check-in-round:{hour}"


def check_in_user_key(day: str, user_id: uuid.UUID | str) -> str:
    return f"push:check-in:{day}:{user_id}"


def check_in_job_id(user_id: uuid.UUID | str, day: str) -> str:
    return f"push-check-in-{user_id}-{day}"


def maybe_start_check_in_reminders(queue: Queue, now: datetime | None = None) -> bool:
    """From worker maintenance: queue this hour's look for check-in reminders that are due, if
    it hasn't been queued yet this hour and APNs is set up. Hours are UTC's, so one in which
    the server's TIMEZONE turns its clocks back isn't skipped; each user's own hour is worked
    out when it runs. Returns whether it queued it. Cheap when there's nothing to do (one Redis
    read)."""
    if not apns.configured():
        return False
    hour = (now or server_time.now()).astimezone(UTC).strftime("%Y-%m-%dT%H")
    key = check_in_hour_key(hour)
    redis: Redis = queue.connection
    if redis.exists(key):
        return False
    if not redis.set(key, "1", nx=True, ex=CHECK_IN_KEY_TTL_S):  # another worker just did
        return False
    try:
        enqueue(queue, queue_check_in_reminders, hour, retry=RETRY)
    except Exception:
        redis.delete(key)  # not queued: the next maintenance run tries again
        raise
    return True


def queue_check_in_reminders(hour: str, *_: object) -> int:
    """Queue a check-in reminder for each user it's due for now (push.check_in_due: their hour
    come, in their time zone), each at most once on their day (a claim per user and day).
    Returns how many it queued. Safe to run again: the claims keep it to one each. `hour` (the
    UTC hour it was queued for) is for its log; a look queued by 0.68.0 passed the server's
    date and hour instead, which does the same."""
    queue = get_queue()
    redis: Redis = queue.connection
    with sync_session() as session:
        if not push.enabled(session):
            return 0
        due = push.check_in_due(session, server_time.now())
    queued = 0
    for user_id, on in due:
        day = on.isoformat()
        claim = check_in_user_key(day, user_id)
        if not redis.set(claim, "1", nx=True, ex=CHECK_IN_KEY_TTL_S):
            continue  # queued already on their day
        try:
            enqueue_unless_active(
                queue,
                check_in_job_id(user_id, day),
                send_check_in_reminder,
                str(user_id),
                day,
                user_id=user_id,
                rate_limit=PUSH_LIMIT,
                retry=PUSH_RETRY,
            )
        except Exception:
            redis.delete(claim)  # not queued: the next hour's look tries again
            raise
        queued += 1
    if queued:
        log.info("push.check_ins_queued", hour=hour, queued=queued)
    return queued


def send_check_in_reminder(user_id: str, day: str) -> str:
    """A reminder to check in on an injury (push.remind_check_in), for `day`. A retry of this
    job (RQ's, after a phone couldn't be reached) sends it again."""
    redis: Redis = get_queue().connection
    job = get_current_job()
    retrying = bool(job and job.retries_left is not None and job.retries_left < PUSH_RETRY.max)

    def run() -> str:
        with sync_session() as session:
            return push.remind_check_in(
                session, redis, uuid.UUID(user_id), date.fromisoformat(day), retrying=retrying
            )

    return _counted("check_in", run)
