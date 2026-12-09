"""Jobs left behind by a worker that died mid-job (a deploy's SIGKILL, a crash): how soon
they're noticed, and what happens to them, their claims and their rate limit slots.

A real worker can't be killed under fakeredis (a forked work horse doesn't share its memory),
so these start a job the way a worker does, leave it there as a dead worker would, and run the
maintenance that a live worker runs every minute (app/worker/worker.py).
"""

import time

import fakeredis
import pytest
from rq import Queue, RateLimit, Retry, SimpleWorker
from rq.job import Job

from app.services import jobs as job_service
from app.worker import jobs
from app.worker.queue import enqueue, enqueue_once
from app.worker.worker import HEARTBEAT_TTL_S, MAINTENANCE_S, TerminatorWorker


def work() -> str:
    return "done"


@pytest.fixture
def q() -> Queue:
    return Queue("recovery", connection=fakeredis.FakeRedis(), is_async=True)


def start_and_die(q: Queue, job: Job) -> TerminatorWorker:
    """What a worker does when it takes a job, and then nothing more: it was killed."""
    worker = TerminatorWorker([q], connection=q.connection)
    taken = Queue.dequeue_any([q], None, connection=q.connection)
    assert taken is not None and taken[0].id == job.id
    worker.prepare_execution(job)
    worker.prepare_job_execution(job)
    assert job.get_status() == "started"
    return worker


def maintenance(q: Queue, after_s: float) -> None:
    """A live worker's maintenance, `after_s` seconds from now."""
    q.started_job_registry.cleanup(timestamp=time.time() + after_s)


def status(q: Queue, job_id: str) -> str:
    return Job.fetch(job_id, connection=q.connection).get_status().value


# --- How soon ---------------------------------------------------------------------------


def test_worker_settings(q):
    worker = TerminatorWorker([q], connection=q.connection)
    job = enqueue(q, work)
    # A heartbeat-sized expiry, not the job's whole timeout plus a minute (31 minutes).
    assert worker.get_heartbeat_ttl(job) == HEARTBEAT_TTL_S < job.timeout
    assert worker.dequeue_timeout == worker.maintenance_interval == MAINTENANCE_S
    assert HEARTBEAT_TTL_S + MAINTENANCE_S <= 3 * 60  # noticed within a few minutes


def test_a_live_job_is_left_alone(q):
    job = enqueue(q, work, retry=Retry(max=1))
    start_and_die(q, job)
    maintenance(q, after_s=HEARTBEAT_TTL_S - 5)  # its heartbeat hasn't expired yet
    assert status(q, job.id) == "started"


def test_heartbeats_keep_a_running_job_alive(q):
    job = enqueue(q, work)
    worker = start_and_die(q, job)
    execution = next(iter(worker.executions.values()))
    # Its worker is alive after all: each heartbeat pushes the expiry on.
    time_in = HEARTBEAT_TTL_S - 5
    with q.connection.pipeline() as pipe:
        execution.heartbeat(q.started_job_registry, HEARTBEAT_TTL_S + time_in, pipe)
        pipe.execute()
    maintenance(q, after_s=HEARTBEAT_TTL_S + 5)
    assert status(q, job.id) == "started"


# --- What happens -----------------------------------------------------------------------


def test_an_abandoned_job_with_retries_runs_again(q):
    job = enqueue(q, work, retry=Retry(max=2))
    start_and_die(q, job)
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)
    assert status(q, job.id) == "queued"
    assert Job.fetch(job.id, connection=q.connection).retries_left == 1
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert status(q, job.id) == "finished"


def test_an_abandoned_job_with_retry_intervals_is_scheduled(q):
    job = enqueue(q, work, retry=Retry(max=3, interval=[60]))
    start_and_die(q, job)
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)
    assert status(q, job.id) == "scheduled"
    assert job.id in q.scheduled_job_registry.get_job_ids()


def test_an_abandoned_job_without_retries_fails(q):
    job = enqueue(q, work)
    start_and_die(q, job)
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)
    assert status(q, job.id) == "failed"
    assert "AbandonedJobError" in (
        job_service.error_line(Job.fetch(job.id, connection=q.connection)) or ""
    )


def test_syncs_and_webhook_events_have_retries():
    assert jobs.SYNC_RETRY.max >= 1 and jobs.WEBHOOK_RETRY.max >= 1


def test_an_abandoned_job_frees_its_rate_limit_slot(q):
    limit = RateLimit("recovery-limit", 1)
    first = enqueue(q, work, rate_limit=limit)
    second = enqueue(q, work, rate_limit=limit)
    assert status(q, second.id) == "rate_limited"
    start_and_die(q, first)
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)
    assert status(q, first.id) == "failed"
    assert status(q, second.id) == "queued"  # it had been waiting for that slot


def test_a_retried_sync_keeps_the_users_claim(q):
    first = enqueue_once(q, "strava:sync:u1", work, retry=Retry(max=1, interval=[60]))
    start_and_die(q, Job.fetch(first.job_id, connection=q.connection))
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)
    again = enqueue_once(q, "strava:sync:u1", work, retry=Retry(max=1, interval=[60]))
    assert not again.created and again.job_id == first.job_id  # still that user's one sync
    assert again.status == "scheduled"


def test_a_failed_abandoned_job_frees_the_users_claim(q):
    first = enqueue_once(q, "strava:sync:u1", work)
    # Until it's noticed, it still looks like that user's running sync.
    start_and_die(q, Job.fetch(first.job_id, connection=q.connection))
    assert not enqueue_once(q, "strava:sync:u1", work).created
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)
    assert enqueue_once(q, "strava:sync:u1", work).created


def test_check_for_stuck_jobs_now(q):
    job = enqueue(q, work)
    start_and_die(q, job)
    assert job_service.clean_up(q) == 0  # not expired yet
    # Its heartbeat expired a while ago.
    registry = q.started_job_registry
    for member in q.connection.zrange(registry.key, 0, -1):
        q.connection.zadd(registry.key, {member: time.time() - 1})
    assert job_service.clean_up(q) == 1
    assert status(q, job.id) == "failed"


# --- What Redis lost ----------------------------------------------------------------------


def test_a_claim_whose_job_redis_lost_is_freed(q):
    # Redis kept the claim but lost the job (e.g. the last second before a crash).
    q.connection.set("strava:sync:u1", "gone")
    assert enqueue_once(q, "strava:sync:u1", work).created


def test_a_registry_entry_whose_job_redis_lost_is_skipped(q):
    job = enqueue(q, work)
    start_and_die(q, job)
    q.connection.delete(job.key)  # the job's hash is gone, its registry entry isn't
    maintenance(q, after_s=HEARTBEAT_TTL_S + 1)  # doesn't raise
    assert job_service.kind_counts(q)  # and the counts still work


@pytest.mark.parametrize("path", ["compose.yaml", "docs/deploy/compose.yaml"])
def test_compose_gives_the_worker_time_to_finish_a_job(path):
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    worker = yaml.safe_load((root / path).read_text())["services"]["worker"]
    # Docker's default is 10 s before SIGKILL; the worker gets longer to finish a job.
    assert worker["stop_grace_period"] == "60s"
