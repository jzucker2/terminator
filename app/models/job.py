"""Background-job schemas (RQ jobs live in Redis, not Postgres)."""

import uuid
from datetime import datetime

from sqlmodel import SQLModel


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
