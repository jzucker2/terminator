import contextlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from redis import Redis
from redis.exceptions import LockError, LockNotOwnedError, WatchError
from rq import Queue, RateLimit, Retry
from rq.exceptions import NoSuchJobError
from rq.job import Dependency, Job, JobStatus

from app.core.config import get_settings

JOB_TIMEOUT_S = 60 * 30
# Statuses that mean a job will still run (or is running). RATE_LIMITED: waiting for a slot
# under its RateLimit (see enqueue). DEFERRED: waiting for the jobs in its `after`;
# READY_TO_ENQUEUE: they've ended, and it's on its way to the queue.
ACTIVE_STATUSES = {
    JobStatus.QUEUED,
    JobStatus.STARTED,
    JobStatus.DEFERRED,
    JobStatus.READY_TO_ENQUEUE,
    JobStatus.SCHEDULED,
    JobStatus.RATE_LIMITED,
}
# Between claiming a key and enqueueing the job, the job doesn't exist yet. A claim is taken
# with this expiry, which is removed once the job is enqueued (see enqueue_once).
CLAIM_GRACE_S = 10


@lru_cache
def get_redis() -> Redis:
    return Redis.from_url(get_settings().redis_url)


@lru_cache
def get_queue() -> Queue:
    settings = get_settings()
    return Queue(settings.queue_name, connection=get_redis(), default_timeout=JOB_TIMEOUT_S)


def enqueue(
    queue: Queue,
    func: Callable[..., Any],
    *args: Any,
    user_id: uuid.UUID | str | None = None,
    job_id: str | None = None,
    rate_limit: RateLimit | None = None,
    retry: Retry | None = None,
    after: list[str] | None = None,
    timeout: int | None = None,
    at: datetime | None = None,
) -> Job:
    """Enqueue a job the way GET /jobs expects: owner in meta, kept for `job_result_ttl_s`.

    Pass `user_id` for jobs a user may poll; jobs without one are visible only to superusers.
    With `rate_limit`, at most its `concurrency` jobs sharing its key are queued or running at
    once (RQ's RateLimit, kept in Redis, so it holds across workers); the rest wait with
    status "rate_limited" and are queued oldest first as slots free up. A synchronous queue
    (tests) runs jobs inline, one at a time, so the limit isn't passed there. With `retry`, a
    failed job runs again after its intervals. With `after` (job ids), it waits (status
    "deferred") until each of those has finished or failed for good; one waiting for a retry
    still holds it back, and one that no longer exists doesn't. `timeout` (seconds) replaces
    the queue's JOB_TIMEOUT_S: RQ stops a job that runs longer (JobTimeoutException). With
    `at` (aware), it waits (status "scheduled") until then; the worker's scheduler queues it.
    A synchronous queue runs it now.
    """
    meta = {"user_id": str(user_id)} if user_id is not None else {}
    options: dict[str, Any] = {
        "meta": meta,
        "result_ttl": get_settings().job_result_ttl_s,
        "job_id": job_id,
        "rate_limit": rate_limit if queue.is_async else None,
        "retry": retry,
        "depends_on": Dependency(jobs=after, allow_failure=True) if after else None,
        "job_timeout": timeout,
    }
    if at is not None and queue.is_async:
        scheduled: Job = queue.enqueue_at(at, func, *args, **options)
        return scheduled
    return queue.enqueue(func, *args, **options)


# enqueue_unless_active's lock on a job id, held only while it checks and enqueues (a few Redis
# calls, normally milliseconds). Its lease (LOCK_TIMEOUT_S) is long, so a slow Redis doesn't
# outlive it; a second caller waits up to LOCK_WAIT_S, longer than the lease, so one left by a
# process that died holding it is waited out rather than failing the next caller.
UNLESS_ACTIVE_LOCK = "terminator:unless-active:"
LOCK_TIMEOUT_S = 30
LOCK_WAIT_S = 35


def enqueue_unless_active(
    queue: Queue,
    job_id: str,
    func: Callable[..., Any],
    *args: Any,
    user_id: uuid.UUID | str | None = None,
    rate_limit: RateLimit | None = None,
    retry: Retry | None = None,
    after: list[str] | None = None,
    timeout: int | None = None,
    at: datetime | None = None,
) -> Job | None:
    """Enqueue `func` under a fixed `job_id`, unless a job with that id is still queued,
    waiting or running (then None). For work keyed by what it's about (one lookup per activity
    and source): asking again while it's pending is a no-op, and once it has finished or failed
    it runs again, taking the id over (and leaving the failed jobs list).

    The check and the enqueue happen under a short Redis lock on the id, so two requests at
    once (a button pressed twice) can't both find none and both enqueue: the second waits, then
    finds the first's job. (Only a Redis slower than the lock's lease, LOCK_TIMEOUT_S, could
    let a second one in; what the first did stands.)"""
    lock = queue.connection.lock(
        f"{UNLESS_ACTIVE_LOCK}{job_id}", timeout=LOCK_TIMEOUT_S, blocking_timeout=LOCK_WAIT_S
    )
    if not lock.acquire():
        raise LockError(f"Couldn't lock {job_id} to queue it")
    try:
        return _enqueue_unless_active(
            queue,
            job_id,
            func,
            *args,
            user_id=user_id,
            rate_limit=rate_limit,
            retry=retry,
            after=after,
            timeout=timeout,
            at=at,
        )
    finally:
        # If the lease ran out first (Redis took over LOCK_TIMEOUT_S), what was done stands and
        # the lock is already gone.
        with contextlib.suppress(LockNotOwnedError):
            lock.release()


def _enqueue_unless_active(
    queue: Queue,
    job_id: str,
    func: Callable[..., Any],
    *args: Any,
    user_id: uuid.UUID | str | None,
    rate_limit: RateLimit | None,
    retry: Retry | None,
    after: list[str] | None,
    timeout: int | None,
    at: datetime | None,
) -> Job | None:
    """enqueue_unless_active's work, under its lock."""
    try:
        old = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    except NoSuchJobError:
        old = None
    if old is not None:
        if old.get_status() in ACTIVE_STATUSES:
            return None
        # Delete the finished or failed one (key and registry entry) rather than overwrite
        # it: RQ keeps an existing key's expiry, so the new job would vanish when the old
        # result expired, perhaps before it ran.
        old.delete()
    return enqueue(
        queue,
        func,
        *args,
        user_id=user_id,
        job_id=job_id,
        rate_limit=rate_limit,
        retry=retry,
        after=after,
        timeout=timeout,
        at=at,
    )


@dataclass(frozen=True)
class Enqueued:
    job_id: str
    status: str
    created: bool  # False if an existing active job was returned instead


def active_job(queue: Queue, job_id: str) -> Job | None:
    """The job with this id, if it's still queued, waiting or running."""
    try:
        job = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    except NoSuchJobError:
        return None
    return job if job.get_status() in ACTIVE_STATUSES else None


def claim_pending(queue: Queue, key: str) -> bool:
    """Whether a claim made by enqueue_once is still pending: its job is queued, waiting or
    running, or it's being enqueued. A claim keeps its CLAIM_GRACE_S expiry until its job is
    queued (enqueue_once removes it then), so one with that expiry is always being enqueued:
    the job may not exist yet, or be saved but not queued (`created`)."""
    raw = queue.connection.get(key)
    if raw is None:
        return False
    ttl = queue.connection.ttl(key)
    if isinstance(ttl, int) and 0 < ttl <= CLAIM_GRACE_S:
        return True
    return active_job(queue, _text(raw)) is not None


def active_ids(queue: Queue, job_ids: list[str]) -> set[str]:
    """Which of these job ids are still queued, waiting or running (fetched in one go)."""
    jobs = Job.fetch_many(job_ids, connection=queue.connection, serializer=queue.serializer)
    return {job.id for job in jobs if job is not None and job.get_status() in ACTIVE_STATUSES}


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _if_holds(redis: Redis, key: str, value: str, *, release: bool) -> None:
    """If `key` still holds `value` (another request may have re-claimed it), delete it
    (`release`) or remove its expiry so it lasts as long as its job."""
    with redis.pipeline() as pipe:
        try:
            pipe.watch(key)  # type: ignore[no-untyped-call]
            current = pipe.get(key)
            if current is not None and _text(current) == value:
                pipe.multi()
                if release:
                    pipe.delete(key)
                else:
                    pipe.persist(key)
                pipe.execute()
            else:
                pipe.unwatch()
        except WatchError:
            pass


def enqueue_once(
    queue: Queue,
    key: str,
    func: Callable[..., Any],
    *args: Any,
    user_id: uuid.UUID | str | None = None,
    replace: bool = False,
    rate_limit: RateLimit | None = None,
    retry: Retry | None = None,
) -> Enqueued:
    """Enqueue `func` unless a job claimed under `key` is still queued, waiting or running.

    The claim is a Redis key holding the job id, set atomically (SET NX), so concurrent
    callers can't both enqueue. With `replace=True` the job is always enqueued and takes
    over the claim, e.g. a new account link whose backfill must run regardless.

    Whether a claim still counts is decided by its job's status, never by a timer: a job can
    wait for a rate limit slot for as long as it takes. So once the job is enqueued the claim
    has no expiry. It's taken with a CLAIM_GRACE_S expiry only to cover the moment before the
    job exists: if the caller dies then, the claim disappears by itself. A claim whose job
    has finished, failed or vanished is freed by the next call. A job waiting to be retried
    (status "scheduled") still holds its claim.
    """
    redis: Redis = queue.connection
    for _ in range(3):
        job_id = uuid.uuid4().hex
        if redis.set(key, job_id, nx=not replace, ex=CLAIM_GRACE_S):
            job = enqueue(
                queue,
                func,
                *args,
                user_id=user_id,
                job_id=job_id,
                rate_limit=rate_limit,
                retry=retry,
            )
            _if_holds(redis, key, job_id, release=False)  # now it lasts as long as the job
            return Enqueued(job.id, job.get_status().value, created=True)

        raw = redis.get(key)
        if raw is None:  # expired or released since our SET; try again
            continue
        held = _text(raw)
        if (active := active_job(queue, held)) is not None:
            return Enqueued(active.id, active.get_status().value, created=False)
        # Still within its grace expiry (claims made before this code had a 12 h expiry, so
        # only a short remaining one counts) and no job yet: being enqueued right now.
        being_enqueued = 0 < redis.ttl(key) <= CLAIM_GRACE_S
        if being_enqueued and not Job.exists(held, connection=queue.connection):
            return Enqueued(held, JobStatus.QUEUED.value, created=False)
        _if_holds(redis, key, held, release=True)  # finished, failed or lost: free it, retry
    raise RuntimeError(f"could not claim {key}")
