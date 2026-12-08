import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from redis import Redis
from redis.exceptions import WatchError
from rq import Queue
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus

from app.core.config import get_settings

JOB_TIMEOUT_S = 60 * 30
# Statuses that mean a job will still run (or is running).
ACTIVE_STATUSES = {JobStatus.QUEUED, JobStatus.STARTED, JobStatus.DEFERRED, JobStatus.SCHEDULED}
# A claim key outlives the longest a job should wait plus run. After that a new job may start
# even if the old one somehow never finished, so a lost job can't block a user forever.
CLAIM_TTL_S = 2 * JOB_TIMEOUT_S
# Between claiming a key and enqueueing the job, the job doesn't exist yet. A claim this
# fresh whose job is missing is treated as "being enqueued", not as stale.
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
) -> Job:
    """Enqueue a job the way GET /jobs expects: owner in meta, kept for `job_result_ttl_s`.

    Pass `user_id` for jobs a user may poll; jobs without one are visible only to superusers.
    """
    meta = {"user_id": str(user_id)} if user_id is not None else {}
    return queue.enqueue(
        func, *args, meta=meta, result_ttl=get_settings().job_result_ttl_s, job_id=job_id
    )


@dataclass(frozen=True)
class Enqueued:
    job_id: str
    status: str
    created: bool  # False if an existing active job was returned instead


def _active(queue: Queue, job_id: str) -> Job | None:
    try:
        job = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    except NoSuchJobError:
        return None
    return job if job.get_status() in ACTIVE_STATUSES else None


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _release_if(redis: Redis, key: str, value: str) -> None:
    """Delete `key` only if it still holds `value` (another request may have re-claimed it)."""
    with redis.pipeline() as pipe:
        try:
            pipe.watch(key)  # type: ignore[no-untyped-call]
            current = pipe.get(key)
            if current is not None and _text(current) == value:
                pipe.multi()
                pipe.delete(key)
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
) -> Enqueued:
    """Enqueue `func` unless a job claimed under `key` is still queued or running.

    The claim is a Redis key holding the job id, set atomically (SET NX), so concurrent
    callers can't both enqueue. With `replace=True` the job is always enqueued and takes
    over the claim, e.g. a new account link whose backfill must run regardless.
    """
    redis: Redis = queue.connection
    for _ in range(3):
        job_id = uuid.uuid4().hex
        if redis.set(key, job_id, nx=not replace, ex=CLAIM_TTL_S):
            job = enqueue(queue, func, *args, user_id=user_id, job_id=job_id)
            return Enqueued(job.id, job.get_status().value, created=True)

        raw = redis.get(key)
        if raw is None:  # expired or released since our SET; try again
            continue
        held = _text(raw)
        if (active := _active(queue, held)) is not None:
            return Enqueued(active.id, active.get_status().value, created=False)
        fresh = redis.ttl(key) > CLAIM_TTL_S - CLAIM_GRACE_S
        if fresh and not Job.exists(held, connection=queue.connection):
            # Claimed moments ago; the other caller is enqueueing it right now.
            return Enqueued(held, JobStatus.QUEUED.value, created=False)
        _release_if(redis, key, held)  # finished, failed or lost: free the claim and retry
    raise RuntimeError(f"could not claim {key}")
