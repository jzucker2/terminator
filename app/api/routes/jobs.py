import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from rq.exceptions import NoSuchJobError
from rq.job import Job
from rq.job import JobStatus as RQJobStatus
from sqlmodel import select
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, QueueDep, SessionDep
from app.models import StravaAccount
from app.models.job import JobSummary
from app.models.strava import JobStatus
from app.services import jobs as job_service
from app.services.jobs import JobFilters
from app.worker.jobs import describe

router = APIRouter(prefix="/jobs", tags=["jobs"])


# Declared before /{job_id} so "/jobs" isn't mistaken for a job id.
@router.get("")
async def list_jobs(
    user: CurrentUser,
    queue: QueueDep,
    source: Annotated[str | None, Query(description='e.g. "strava"')] = None,
    kind: Annotated[str | None, Query(description='e.g. "strava_sync", "strava_webhook"')] = None,
    state: Annotated[RQJobStatus | None, Query(alias="status")] = None,
    since: Annotated[
        datetime | None, Query(description="Enqueued at or after (ISO 8601; TIMEZONE if no offset)")
    ] = None,
    all_users: Annotated[
        bool, Query(description="Superusers only: include every user's jobs and system jobs")
    ] = False,
    limit: Annotated[int, Query(ge=0, le=100, description="How many recent jobs to list")] = 20,
) -> JobSummary:
    """Count your background jobs by status, source and kind, and list the most recent.

    Only jobs Redis still holds are counted: finished jobs are kept for `retention_s`
    seconds, failed ones for a year.
    """
    if all_users and not user.is_superuser:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "all_users requires a superuser")
    filters = JobFilters(
        user_id=None if all_users else user.id,
        source=source,
        kind=kind,
        status=state.value if state else None,
        since=since,
    )
    return await run_in_threadpool(job_service.summarize, queue, filters, limit)


@router.get("/{job_id}")
async def get_job(
    job_id: str, user: CurrentUser, queue: QueueDep, session: SessionDep
) -> JobStatus:
    """A job of yours: its status, result and error; and, for a Strava sync, whether it gets
    everything (`full`)."""
    try:
        job = Job.fetch(job_id, connection=queue.connection)
    except (NoSuchJobError, ValueError):  # ValueError: not an id a job can have
        job = None
    # Yours; a superuser may read anyone's (Admin > Push notifications' tests, say).
    if job is None or (job.meta.get("user_id") != str(user.id) and not user.is_superuser):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    status_ = job.get_status().value
    error = job_service.error_line(job) if status_ == "failed" else None
    full = None
    if describe(job.func_name)[1] == "strava_sync":
        owner = job.meta.get("user_id")
        account = None
        if owner:
            query = select(StravaAccount).where(StravaAccount.user_id == uuid.UUID(owner))
            account = (await session.exec(query)).first()
        full = job_service.sync_full(job, account)
    return JobStatus(
        job_id=job.id, status=status_, result=job.return_value(), error=error, full=full
    )
