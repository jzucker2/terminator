"""Jobs left behind by a worker that died mid-job (a deploy's SIGKILL, a crash): how soon
they're noticed, and what happens to them, their claims and their rate limit slots.

A real worker can't be killed under fakeredis (a forked work horse doesn't share its memory),
so these start a job the way a worker does, leave it there as a dead worker would, and run the
maintenance that a live worker runs every minute, idle or busy (app/worker/worker.py).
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


# Timing is stated against a job's own expiry (its score in the started registry), never the
# wall clock, so no test depends on how fast it runs.


def score(q: Queue, job: Job) -> float:
    """When `job`'s heartbeat expires (a Unix time)."""
    registry = q.started_job_registry
    for member, value in q.connection.zrange(registry.key, 0, -1, withscores=True):
        if member.decode().startswith(f"{job.id}:"):
            return float(value)
    raise AssertionError(f"{job.id} isn't in the started registry")


def maintenance(q: Queue, job: Job, after_expiry_s: float) -> None:
    """A live worker's maintenance, run `after_expiry_s` seconds after `job`'s heartbeat
    expires (negative: before it does)."""
    q.started_job_registry.cleanup(timestamp=score(q, job) + after_expiry_s)


def expire(q: Queue, job: Job) -> None:
    """Make `job`'s heartbeat long expired, for maintenance that reads the clock itself."""
    registry = q.started_job_registry
    for member in q.connection.zrange(registry.key, 0, -1):
        if member.decode().startswith(f"{job.id}:"):
            q.connection.zadd(registry.key, {member: 0})


def status(q: Queue, job_id: str) -> str:
    return Job.fetch(job_id, connection=q.connection).get_status().value


# --- How soon ---------------------------------------------------------------------------


def test_worker_settings(q):
    worker = TerminatorWorker([q], connection=q.connection)
    job = enqueue(q, work)
    # A heartbeat-sized expiry, not the job's whole timeout (RQ's SimpleWorker does that).
    assert worker.get_heartbeat_ttl(job) == HEARTBEAT_TTL_S < job.timeout
    assert worker.dequeue_timeout == worker.maintenance_interval == MAINTENANCE_S
    assert HEARTBEAT_TTL_S + MAINTENANCE_S <= 3 * 60  # noticed within a few minutes


def test_a_live_job_is_left_alone(q):
    job = enqueue(q, work, retry=Retry(max=1))
    start_and_die(q, job)
    maintenance(q, job, after_expiry_s=-1)  # its heartbeat hasn't expired yet
    assert status(q, job.id) == "started"


def test_heartbeats_keep_a_running_job_alive(q):
    job = enqueue(q, work)
    worker = start_and_die(q, job)
    execution = next(iter(worker.executions.values()))
    first_expiry = score(q, job)
    # Its worker is alive after all: a heartbeat pushes the expiry on (here by a whole extra
    # heartbeat's worth, as if sent a heartbeat later).
    with q.connection.pipeline() as pipe:
        execution.heartbeat(q.started_job_registry, 2 * HEARTBEAT_TTL_S, pipe)
        pipe.execute()
    assert score(q, job) > first_expiry + 1
    q.started_job_registry.cleanup(timestamp=first_expiry + 1)  # past the first expiry
    assert status(q, job.id) == "started"


def test_an_idle_workers_own_maintenance_finds_an_abandoned_job(q):
    job = enqueue(q, work, retry=Retry(max=1))
    start_and_die(q, job)
    expire(q, job)
    # What a new worker does on startup and then every MAINTENANCE_S while idle.
    TerminatorWorker([q], connection=q.connection).run_maintenance_tasks()
    assert status(q, job.id) == "queued"


def test_a_busy_worker_finds_an_abandoned_job_between_heartbeats(q):
    """With one worker, the dead worker's job is found while the new one runs a long sync,
    not only when that sync ends (RQ's own worker does no maintenance during a job)."""
    dead = enqueue(q, work, retry=Retry(max=1))
    start_and_die(q, dead)
    expire(q, dead)
    mine = enqueue(q, work)
    worker = start_and_die(q, mine)  # alive this time: it's running `mine`
    execution = next(iter(worker.executions.values()))
    worker.last_cleaned_at = None  # maintenance is due
    sent_at = int(time.time())
    worker.maintain_heartbeats(mine, execution)
    assert status(q, dead.id) == "queued"  # retried
    assert status(q, mine.id) == "started"  # its own job is untouched
    assert score(q, mine) >= sent_at + HEARTBEAT_TTL_S  # and its heartbeat renewed


def test_a_busy_worker_runs_maintenance_only_when_due(q, monkeypatch):
    from datetime import UTC, datetime, timedelta

    mine = enqueue(q, work)
    worker = start_and_die(q, mine)
    execution = next(iter(worker.executions.values()))
    ran: list[bool] = []
    monkeypatch.setattr(worker, "run_maintenance_tasks", lambda: ran.append(True))
    # It just ran (set ahead, so it isn't due again however slowly this test runs).
    worker.last_cleaned_at = datetime.now(UTC) + timedelta(hours=1)
    worker.maintain_heartbeats(mine, execution)
    assert ran == []


def test_failed_maintenance_doesnt_stop_a_busy_workers_heartbeats(q, monkeypatch):
    mine = enqueue(q, work)
    worker = start_and_die(q, mine)
    execution = next(iter(worker.executions.values()))
    expire(q, mine)  # so the renewed expiry is plainly later, without waiting

    def broken() -> None:
        raise ConnectionError("redis blinked")

    monkeypatch.setattr(worker, "run_maintenance_tasks", broken)
    worker.last_cleaned_at = None
    sent_at = int(time.time())
    worker.maintain_heartbeats(mine, execution)  # doesn't raise
    assert score(q, mine) >= sent_at + HEARTBEAT_TTL_S
    assert status(q, mine.id) == "started"


# --- What happens -----------------------------------------------------------------------


def test_an_abandoned_job_with_retries_runs_again(q):
    job = enqueue(q, work, retry=Retry(max=2))
    start_and_die(q, job)
    maintenance(q, job, after_expiry_s=1)
    assert status(q, job.id) == "queued"
    assert Job.fetch(job.id, connection=q.connection).retries_left == 1
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert status(q, job.id) == "finished"


def test_an_abandoned_job_with_retry_intervals_is_scheduled(q):
    job = enqueue(q, work, retry=Retry(max=3, interval=[60]))
    start_and_die(q, job)
    maintenance(q, job, after_expiry_s=1)
    assert status(q, job.id) == "scheduled"
    assert job.id in q.scheduled_job_registry.get_job_ids()


def test_an_abandoned_job_without_retries_fails(q):
    job = enqueue(q, work)
    start_and_die(q, job)
    maintenance(q, job, after_expiry_s=1)
    assert status(q, job.id) == "failed"
    # Said plainly, with no UTC time in it (the page shows when it ended, in local time).
    error = job_service.error_line(Job.fetch(job.id, connection=q.connection))
    assert error == job_service.ABANDONED_TEXT
    assert "+00:00" not in error


def test_syncs_and_webhook_events_have_retries():
    assert jobs.SYNC_RETRY.max >= 1 and jobs.WEBHOOK_RETRY.max >= 1


def test_an_abandoned_job_frees_its_rate_limit_slot(q):
    limit = RateLimit("recovery-limit", 1)
    first = enqueue(q, work, rate_limit=limit)
    second = enqueue(q, work, rate_limit=limit)
    assert status(q, second.id) == "rate_limited"
    start_and_die(q, first)
    maintenance(q, first, after_expiry_s=1)
    assert status(q, first.id) == "failed"
    assert status(q, second.id) == "queued"  # it had been waiting for that slot


def test_a_retried_sync_keeps_the_users_claim(q):
    first = enqueue_once(q, "strava:sync:u1", work, retry=Retry(max=1, interval=[60]))
    start_and_die(q, Job.fetch(first.job_id, connection=q.connection))
    maintenance(q, Job.fetch(first.job_id, connection=q.connection), after_expiry_s=1)
    again = enqueue_once(q, "strava:sync:u1", work, retry=Retry(max=1, interval=[60]))
    assert not again.created and again.job_id == first.job_id  # still that user's one sync
    assert again.status == "scheduled"


def test_a_failed_abandoned_job_frees_the_users_claim(q):
    first = enqueue_once(q, "strava:sync:u1", work)
    # Until it's noticed, it still looks like that user's running sync.
    start_and_die(q, Job.fetch(first.job_id, connection=q.connection))
    assert not enqueue_once(q, "strava:sync:u1", work).created
    maintenance(q, Job.fetch(first.job_id, connection=q.connection), after_expiry_s=1)
    assert enqueue_once(q, "strava:sync:u1", work).created


def test_check_for_stuck_jobs_now(q):
    job = enqueue(q, work)
    start_and_die(q, job)
    assert job_service.clean_up(q) == 0  # not expired yet
    expire(q, job)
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
    maintenance(q, job, after_expiry_s=1)  # doesn't raise
    assert job_service.kind_counts(q)  # and the counts still work


@pytest.mark.parametrize("path", ["compose.yaml", "docs/deploy/compose.yaml"])
def test_compose_gives_the_worker_time_to_finish_a_job(path):
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    worker = yaml.safe_load((root / path).read_text())["services"]["worker"]
    # Docker's default is 10 s before SIGKILL; the worker gets longer to finish a job.
    assert worker["stop_grace_period"] == "60s"


def test_check_now_leaves_it_to_a_worker_already_cleaning(q):
    """Two cleanups at once could both retry a job (it would run twice): the button takes the
    workers' maintenance lock, and skips if a worker holds it."""
    job = enqueue(q, work, retry=Retry(max=2))
    start_and_die(q, job)
    expire(q, job)
    assert q.acquire_maintenance_lock()  # a worker is cleaning
    job_service.clean_up(q)
    assert status(q, job.id) == "started"  # left to that worker
    q.release_maintenance_lock()
    job_service.clean_up(q)
    assert status(q, job.id) == "queued"
    assert Job.fetch(job.id, connection=q.connection).retries_left == 1  # retried once
    assert not q.connection.exists(q.registry_cleaning_key)  # and the lock released


def test_maintenance_isnt_logged_every_minute_unless_debugging(q, caplog):
    import logging

    worker = TerminatorWorker([q], connection=q.connection)
    TerminatorWorker([q], connection=q.connection)  # a second worker adds no second filter
    assert sum(type(f).__name__ == "QuietMaintenance" for f in worker.log.filters) == 1
    # The tests' in-process migrations (alembic's fileConfig) disable loggers that already
    # exist, rq.worker among them; the worker container never runs migrations.
    was_disabled, worker.log.disabled = worker.log.disabled, False
    worker.log.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="rq.worker"):
            worker.clean_registries()
        assert "cleaning registries" not in caplog.text
        with caplog.at_level(logging.DEBUG, logger="rq.worker"):
            worker.clean_registries()
        assert "cleaning registries" in caplog.text
    finally:
        worker.log.removeHandler(caplog.handler)
        worker.log.disabled = was_disabled
