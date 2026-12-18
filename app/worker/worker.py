"""The RQ worker, tuned so a job left behind by a killed worker is noticed in minutes.

RQ keeps each running job in its StartedJobRegistry with an expiry that the worker's heartbeat
pushes forward (every `job_monitoring_interval`, 30 s, to HEARTBEAT_TTL_S ahead). When a worker
dies mid-job (a deploy's SIGKILL, an out-of-memory kill, a crash) the heartbeat stops; once the
expiry passes, the next maintenance run by any worker treats the job as abandoned: it's retried
if it has retries left (see `Retry` in jobs.py and followups.py), otherwise moved to failed, and
its RateLimit slot is freed. Until then it still looks "started", so the user's one-sync claim
and the STRAVA_SYNC_CONCURRENCY slot stay taken.

RQ runs that maintenance rarely: every 10 minutes, and only between jobs. An idle worker
reaches it only when its blocking wait for new jobs ends (worker_ttl - 15, about 7 minutes),
and a busy one not at all until its job ends, which for a backfill can be half an hour. With
one worker, that's the usual case after a restart: the new worker takes a long sync while the
dead worker's job still looks started. This worker runs maintenance every MAINTENANCE_S, idle
(its wait is that long) or busy (from the heartbeat it sends while a job runs), so an abandoned
job is retried or failed within about HEARTBEAT_TTL_S + MAINTENANCE_S.
"""

import logging
from typing import Any

from rq import Worker
from rq.executions import Execution
from rq.job import Job

MAINTENANCE_S = 60  # how often a worker, idle or busy, cleans up (abandoned jobs, slots)
MONITOR_S = 30  # how often a running job's heartbeat is renewed (RQ's default)
HEARTBEAT_TTL_S = MONITOR_S + 60  # a job with no heartbeat for this long is abandoned


class QuietMaintenance(logging.Filter):
    """RQ logs each maintenance run at INFO, which every minute is two lines a minute of noise.
    Keeps them only when the worker logs at DEBUG (LOG_LEVEL=debug)."""

    MESSAGES = ("Worker %s: cleaning registries", "Worker %s: cleaning group registries")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and record.msg.startswith(self.MESSAGES):
            return logging.getLogger(record.name).isEnabledFor(logging.DEBUG)
        return True


class TerminatorWorker(Worker):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("maintenance_interval", MAINTENANCE_S)
        kwargs.setdefault("job_monitoring_interval", MONITOR_S)
        super().__init__(*args, **kwargs)
        if not any(isinstance(f, QuietMaintenance) for f in self.log.filters):
            self.log.addFilter(QuietMaintenance())

    def get_heartbeat_ttl(self, job: Job, working_time: float = 0.0) -> int:
        """A running job's registry expiry: a little more than one heartbeat. RQ's forking
        worker already does this (its SimpleWorker uses the job's whole timeout); pinned here
        so the time to notice a dead job doesn't change with RQ. The job's own timeout still
        applies: the worker kills a job that runs longer."""
        return HEARTBEAT_TTL_S

    def maintain_heartbeats(self, job: Job, execution: Execution) -> None:
        """Every MONITOR_S while a job runs: RQ's heartbeat, then maintenance if it's due, so
        jobs abandoned by another worker are found while this one is busy. Our own job's
        heartbeat was just renewed, so maintenance never takes it for abandoned. A failure
        here must not stop the heartbeats (the job would then look abandoned itself)."""
        super().maintain_heartbeats(job, execution)
        if self.should_run_maintenance_tasks:
            try:
                self.run_maintenance_tasks()
            except Exception:
                self.log.exception("Worker %s: maintenance during a job failed", self.name)

    def run_maintenance_tasks(self) -> None:
        """RQ's maintenance, then the nightly syncs (if STRAVA_NIGHTLY_SYNCS is on and the
        Strava webhook off, see jobs.maybe_start_nightly_syncs) and the full details trickle (see
        followups.maybe_start_trickle) if they're due, the hour's injury check-in reminders
        (followups.maybe_start_check_in_reminders), and clearing deletion records over 30 days
        old (changes.purge, hourly). A failure in one must not stop maintenance, or the
        others."""
        super().run_maintenance_tasks()  # type: ignore[no-untyped-call]
        # Imported here: the worker module stays light to import.
        from app.worker import followups, jobs

        try:
            jobs.maybe_start_nightly_syncs(self.queues[0])
        except Exception:
            self.log.exception("Worker %s: starting the nightly syncs failed", self.name)
        try:
            followups.maybe_start_trickle(self.queues[0])
        except Exception:
            self.log.exception("Worker %s: starting the full details trickle failed", self.name)
        try:
            followups.maybe_start_check_in_reminders(self.queues[0])
        except Exception:
            self.log.exception("Worker %s: starting check-in reminders failed", self.name)
        try:
            from app.core.db import sync_session
            from app.services import changes

            with sync_session() as session:
                changes.purge(session, self.queues[0].connection)
        except Exception:
            self.log.exception("Worker %s: clearing old deletion records failed", self.name)

    @property
    def dequeue_timeout(self) -> int:
        """How long an idle worker blocks waiting for a job before looping, which is when it
        runs maintenance (RQ: worker_ttl - 15, about 7 minutes)."""
        return MAINTENANCE_S
