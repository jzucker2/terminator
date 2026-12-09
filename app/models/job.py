"""Background-job schemas (RQ jobs live in Redis, not Postgres)."""

import uuid
from datetime import datetime

from sqlmodel import Field, SQLModel


class JobInfo(SQLModel):
    job_id: str
    source: str  # where the work comes from, e.g. "strava"
    kind: str  # what the job does, e.g. "strava_sync"
    status: str
    user_id: uuid.UUID | None  # None for system jobs such as webhook events
    enqueued_at: datetime | None
    started_at: datetime | None
    ended_at: datetime | None
    error: str | None = None  # last line of the exception, failed jobs only


class JobSummary(SQLModel):
    total: int
    by_status: dict[str, int]
    by_source: dict[str, int]
    by_kind: dict[str, int]
    # Finished jobs are forgotten after this many seconds, so totals only cover that window.
    # Failed jobs are kept for a year.
    retention_s: int
    items: list[JobInfo]  # newest first, at most `limit`


class JobKindCounts(SQLModel):
    """One kind of job across all users (GET /admin/jobs, the admin Jobs page)."""

    source: str
    kind: str
    waiting: int  # queued, waiting for a rate limit slot, or scheduled (e.g. to be retried)
    running: int
    failed: int  # kept for a year, until retried or cleared
    finished: int  # within retention_s


class CleanupResult(SQLModel):
    abandoned: int  # jobs whose worker had died: retried, or moved to failed


class RetryResult(SQLModel):
    requeued: int


class ClearResult(SQLModel):
    cleared: int


class DetailsBackfill(SQLModel):
    # How many activities to get full details for (the newest without them).
    count: int = Field(ge=1, le=100)


class LookupQueued(SQLModel):
    job_id: str
    status: str
    already_queued: bool
