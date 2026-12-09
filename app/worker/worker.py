"""The RQ worker, tuned so a job left behind by a killed worker is noticed in minutes.

RQ keeps each running job in its StartedJobRegistry with an expiry that the worker's heartbeat
pushes forward (every `job_monitoring_interval`, 30 s). When a worker dies mid-job (a deploy's
SIGKILL, an out-of-memory kill, a crash) the heartbeat stops; once the expiry passes, the next
maintenance run by any worker treats the job as abandoned: it's retried if it has retries left
(see `Retry` in jobs.py and followups.py), otherwise moved to failed, and its RateLimit slot is
freed. Until then it still looks "started", so the user's one-sync claim and the
STRAVA_SYNC_CONCURRENCY slot stay taken.

RQ's defaults make that wait long: a forking worker sets the expiry to the job's whole
timeout plus a minute (31 minutes for ours), and an idle worker only runs maintenance when its
blocking wait for new jobs ends (about 7 minutes). This worker uses a heartbeat-sized expiry
(HEARTBEAT_TTL_S) and wakes every MAINTENANCE_S, so an abandoned job is retried or failed
within about HEARTBEAT_TTL_S + MAINTENANCE_S.
"""

from typing import Any

from rq import Worker
from rq.job import Job

MAINTENANCE_S = 60  # how often an idle worker cleans registries (abandoned jobs, slots)
MONITOR_S = 30  # how often a running job's heartbeat is renewed (RQ's default)
HEARTBEAT_TTL_S = MONITOR_S + 60  # a job with no heartbeat for this long is abandoned


class TerminatorWorker(Worker):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("maintenance_interval", MAINTENANCE_S)
        kwargs.setdefault("job_monitoring_interval", MONITOR_S)
        super().__init__(*args, **kwargs)

    def get_heartbeat_ttl(self, job: Job, working_time: float = 0.0) -> int:
        """A running job's registry expiry: a little more than one heartbeat, not its whole
        timeout (RQ's forking worker), so a dead worker's job expires soon. The job's own
        timeout still applies: the worker kills a job that runs longer."""
        return HEARTBEAT_TTL_S

    @property
    def dequeue_timeout(self) -> int:
        """How long an idle worker blocks waiting for a job before looping, which is when it
        runs maintenance (RQ: worker_ttl - 15, about 7 minutes)."""
        return MAINTENANCE_S
