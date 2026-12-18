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
from rq.registry import clean_registries

from app.core.config import get_settings
from app.core.time import with_server_tz
from app.models import StravaAccount
from app.models.job import JobInfo, JobKindCounts, JobSummary
from app.services import strava
from app.worker import followups
from app.worker import jobs as job_functions
from app.worker.jobs import JOB_KINDS, describe
from app.worker.queue import enqueue_once

# Every place a job can be besides the queue itself.
_REGISTRIES = (
    "started_job_registry",
    "finished_job_registry",
    "failed_job_registry",
    "deferred_job_registry",
    "ready_job_registry",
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


# What RQ records for a job whose worker died, with a UTC time ("Moved to FailedJobRegistry,
# due to AbandonedJobError, at 2026-12-09 00:34:57+00:00"): said plainly instead, without the
# time, which is the job's `ended_at` (shown in local time beside it).
ABANDONED = "AbandonedJobError"
ABANDONED_TEXT = (
    "The worker stopped while running it (a restart or crash), and it had no retries left "
    f"({ABANDONED})."
)


def error_line(job: Job) -> str | None:
    """Last line of a failed job's traceback, e.g. "LookupError: ..."."""
    latest = job.latest_result()
    if latest is None or not latest.exc_string:
        return None
    line = latest.exc_string.strip().splitlines()[-1]
    return ABANDONED_TEXT if f"due to {ABANDONED}" in line else line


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


@dataclass(frozen=True)
class LastRun:
    """Where a job with a known id is (its last run, while Redis keeps it): for pages that
    show one job's answer, such as Admin > Push notifications' tests and checks."""

    status: str  # RQ's: queued, started, finished, failed, scheduled (a retry waiting), ...
    result: str | None  # what it returned, once finished
    reason: str | None  # meta["reason"], if the job left one (Apple's word, for a check)
    ended_at: datetime | None


def last_runs(queue: Queue, job_ids: list[str]) -> dict[str, LastRun]:
    """The jobs among `job_ids` that Redis still holds, by id."""
    found: dict[str, LastRun] = {}
    jobs = Job.fetch_many(job_ids, connection=queue.connection, serializer=queue.serializer)
    for job_id, job in zip(job_ids, jobs, strict=True):
        if job is None:
            continue
        status = job.get_status(refresh=False)
        value = job.return_value() if status is not None and status.value == "finished" else None
        ended = job.ended_at
        found[job_id] = LastRun(
            status=status.value if status is not None else "unknown",
            result=value if isinstance(value, str) else None,
            reason=job.meta.get("reason"),
            ended_at=ended.replace(tzinfo=UTC) if ended and ended.tzinfo is None else ended,
        )
    return found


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


# Statuses as the admin Jobs page groups them.
_WAITING = {"queued", "rate_limited", "scheduled", "deferred", "ready_to_enqueue"}


def _all_infos(queue: Queue) -> list[tuple[JobInfo, Job]]:
    found = []
    for batch in batched(_job_ids(queue), _FETCH_BATCH, strict=False):
        for job in Job.fetch_many(batch, connection=queue.connection, serializer=queue.serializer):
            if job is not None and job.origin == queue.name:
                found.append((_info(job), job))
    return found


def kind_counts(queue: Queue) -> list[JobKindCounts]:
    """Every kind of job (each registered one, even with none yet), with counts by state."""
    counts = {
        kind: JobKindCounts(source=s, kind=kind, waiting=0, running=0, failed=0, finished=0)
        for s, kind in JOB_KINDS.values()
    }
    for info, _ in _all_infos(queue):
        row = counts.setdefault(
            info.kind,
            JobKindCounts(
                source=info.source, kind=info.kind, waiting=0, running=0, failed=0, finished=0
            ),
        )
        if info.status in _WAITING:
            row.waiting += 1
        elif info.status == "started":
            row.running += 1
        elif info.status == "failed":
            row.failed += 1
        elif info.status == "finished":
            row.finished += 1
    return list(counts.values())


def sync_full(job: Job, account: StravaAccount | None) -> bool | None:
    """Whether a Strava sync job gets everything: as it decided when it started (full if any
    attempt was), or as its result says (a sync finished before it recorded that), or, still
    queued, as it will (asked for, or `account` has no completed sync yet). None for other
    jobs."""
    if describe(job.func_name)[1] != "strava_sync":
        return None
    started = job.meta.get(job_functions.SYNC_FULL_META)
    if started is not None:
        return bool(started)
    if job.is_finished:
        result = job.return_value()
        if isinstance(result, dict) and isinstance(result.get("full"), bool):
            return bool(result["full"])
    asked = job.args[1] if len(job.args) > 1 else job.kwargs.get("full", False)
    return strava.is_full_sync(account, bool(asked))


def _resubmit(queue: Queue, job: Job) -> None:
    """Run a failed job again. Jobs that are one per user at a time go back through their
    claim (enqueue_once), so a retry never runs beside one already queued for that user;
    others are requeued as they were (same id and arguments)."""
    kind = describe(job.func_name)[1]
    owner = job.meta.get("user_id")
    if kind == "strava_sync" and owner:
        enqueue_once(
            queue,
            job_functions.strava_sync_key(owner),
            job_functions.sync_strava_activities,
            *job.args,
            user_id=owner,
            rate_limit=job_functions.strava_sync_limit(),
            retry=job_functions.SYNC_RETRY,
        )
    elif kind == "strava_unlisted" and owner:
        job_functions.queue_unlisted_check(queue, owner)
    elif kind == "lookup_missing":
        target = job.args[0] if job.args else None
        enqueue_once(
            queue, followups.missing_key(target), followups.lookup_missing, target, user_id=owner
        )
    elif kind == "details_backfill":
        target, count = job.args
        enqueue_once(
            queue,
            followups.backfill_key(target),
            followups.backfill_details,
            target,
            count,
            user_id=owner,
        )
    else:
        queue.failed_job_registry.requeue(job)
        return
    queue.failed_job_registry.remove(job, delete_job=True)


def _failed(queue: Queue, kind: str) -> list[Job]:
    """Failed jobs of this kind (as `describe` names it, so an old release's kinds too)."""
    found = []
    ids = queue.failed_job_registry.get_job_ids()
    for batch in batched(ids, _FETCH_BATCH, strict=False):
        for job in Job.fetch_many(batch, connection=queue.connection, serializer=queue.serializer):
            if job is not None and describe(job.func_name)[1] == kind:
                found.append(job)
    return found


def retry_failed(queue: Queue, kind: str) -> int:
    """Run every failed job of this kind again. Returns how many."""
    failed = _failed(queue, kind)
    if kind == "details":
        return _respace_details(queue, failed)
    for job in failed:
        _resubmit(queue, job)
    return len(failed)


def _respace_details(queue: Queue, failed: list[Job]) -> int:
    """Failed details jobs go back spaced out like a backfill's, not all at once: many fail
    together when Strava's rate limit runs out, and back to back they'd use it up again. Ones
    without a start time (STRAVA_DETAILS_PER_DAY booked up to the horizon) stay failed.
    Each new job takes its failed one's id, and queueing it deletes the failed one; if a job for
    that activity appeared meanwhile, it's left as it is (it's doing the same work) and the
    slot is given back. Returns how many went back."""
    slots = followups.reserve_slots(queue.connection, len(failed)) if failed else []
    requeued, unused = 0, []
    for job, t in zip(failed, slots, strict=False):
        activity_id, only_missing = job.args[:2]  # an older release's have no `spaced`
        owner = job.meta.get("user_id")
        if followups.queue_details(
            queue,
            uuid.UUID(activity_id),
            uuid.UUID(owner) if owner else None,
            only_missing=only_missing,
            at=datetime.fromtimestamp(t, UTC),
            job_id=job.id,
        ):
            requeued += 1
        else:
            unused.append(t)
    followups.release_slots(queue.connection, unused)
    return requeued


def count_failed(queue: Queue, kind: str) -> int:
    """How many failed jobs of this kind there are."""
    return len(_failed(queue, kind))


def clear_failed(queue: Queue, kind: str) -> int:
    """Delete every failed job of this kind (otherwise kept a year), any kind, including an
    old release's that can't be retried. Returns how many. Their errors go with them."""
    failed = _failed(queue, kind)
    for job in failed:
        queue.failed_job_registry.remove(job, delete_job=True)
    return len(failed)


def clean_up(queue: Queue) -> int:
    """What a worker's maintenance does every minute (app/worker/worker.py), now: jobs whose
    worker died are retried (if they have retries left) or moved to failed, freeing their
    claims and rate limit slots. Returns how many such jobs there were."""
    abandoned = len(queue.started_job_registry.get_expired_job_ids())
    # Under the workers' lock: two cleanups at once could both retry the same job, which
    # would then run twice. Held by a worker, it's cleaning right now, which comes to the same.
    if queue.acquire_maintenance_lock():
        try:
            clean_registries(queue)
        finally:
            queue.release_maintenance_lock()  # type: ignore[no-untyped-call]
    return abandoned
