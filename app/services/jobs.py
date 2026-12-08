"""Summaries of RQ jobs. Sync (redis-py): call from routes with run_in_threadpool.

RQ has no index by owner or kind, so this reads every job Redis still holds for the
queue. That's fine at this app's size; revisit if retained jobs reach the tens of thousands.
"""

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched

from rq import Queue
from rq.job import Job
from rq.rate_limit import RateLimitRegistry

from app.core.config import get_settings
from app.core.time import with_server_tz
from app.models.job import JobInfo, JobSummary
from app.worker.jobs import describe

# Every place a job can be besides the queue itself.
_REGISTRIES = (
    "started_job_registry",
    "finished_job_registry",
    "failed_job_registry",
    "deferred_job_registry",
    "scheduled_job_registry",
    "canceled_job_registry",
)
_FETCH_BATCH = 500


@dataclass(frozen=True)
class JobFilters:
    user_id: uuid.UUID | None  # None means every user's jobs and system jobs
    source: str | None = None
    kind: str | None = None
    status: str | None = None
    since: datetime | None = None  # enqueued at or after; naive values use TIMEZONE


def error_line(job: Job) -> str | None:
    """Last line of a failed job's traceback, e.g. "LookupError: ..."."""
    latest = job.latest_result()
    if latest is None or not latest.exc_string:
        return None
    return latest.exc_string.strip().splitlines()[-1]


def _job_ids(queue: Queue) -> list[str]:
    ids = list(queue.get_job_ids())
    for attr in _REGISTRIES:
        ids.extend(getattr(queue, attr).get_job_ids())
    # Jobs waiting for a RateLimit slot are in no queue or registry above. (A rate limit can
    # span queues; jobs from other queues are dropped in summarize.)
    for limit in RateLimitRegistry.all(queue.connection):
        ids.extend(limit.get_rate_limited_job_ids())
    return list(dict.fromkeys(ids))  # de-duplicate, keep order


def _info(job: Job) -> JobInfo:
    source, kind = describe(job.func_name)
    owner = job.meta.get("user_id")
    return JobInfo(
        job_id=job.id,
        source=source,
        kind=kind,
        status=job.get_status(refresh=False).value,
        user_id=uuid.UUID(owner) if owner else None,
        enqueued_at=job.enqueued_at or job.created_at,
        started_at=job.started_at,
        ended_at=job.ended_at,
    )


def _matches(info: JobInfo, f: JobFilters, since: datetime | None) -> bool:
    return (
        (f.user_id is None or info.user_id == f.user_id)
        and (f.source is None or info.source == f.source)
        and (f.kind is None or info.kind == f.kind)
        and (f.status is None or info.status == f.status)
        and (since is None or (info.enqueued_at is not None and info.enqueued_at >= since))
    )


def summarize(queue: Queue, filters: JobFilters, limit: int) -> JobSummary:
    since = with_server_tz(filters.since)

    found: list[tuple[JobInfo, Job]] = []
    for batch in batched(_job_ids(queue), _FETCH_BATCH, strict=False):
        jobs = Job.fetch_many(batch, connection=queue.connection, serializer=queue.serializer)
        for job in jobs:
            if job is None or job.origin != queue.name:  # expired, or from another queue
                continue
            info = _info(job)
            if _matches(info, filters, since):
                found.append((info, job))

    oldest = datetime.min.replace(tzinfo=UTC)
    found.sort(key=lambda pair: pair[0].enqueued_at or oldest, reverse=True)
    items = []
    for info, job in found[:limit]:
        if info.status == "failed" and (latest := job.latest_result()) is not None:
            info.error = error_line(job)
            # RQ doesn't always set ended_at on failure; the failure result has the time.
            info.ended_at = info.ended_at or latest.created_at
        items.append(info)

    infos = [info for info, _ in found]
    return JobSummary(
        total=len(infos),
        by_status=dict(Counter(i.status for i in infos)),
        by_source=dict(Counter(i.source for i in infos)),
        by_kind=dict(Counter(i.kind for i in infos)),
        retention_s=get_settings().job_result_ttl_s,
        items=items,
    )
