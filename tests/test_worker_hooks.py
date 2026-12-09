"""TerminatorWorker overrides two of RQ's Worker methods: `run_maintenance_tasks` (RQ's
cleanup, then the nightly full details trickle) and `maintain_heartbeats` (which also runs
maintenance while a job runs). Overriding is RQ's documented way to customise its worker, but
nothing would fail if an RQ upgrade renamed one or stopped calling it: the override would just
never run. Other tests call the overrides directly; these run RQ's own loops (`work`, and the
monitor loop around a forked job) and check that those loops still reach our code.
"""

import time

import fakeredis
import pytest
from rq import Queue

from app.worker import followups
from app.worker.queue import enqueue
from app.worker.worker import TerminatorWorker


def slow() -> str:
    time.sleep(3)
    return "done"


@pytest.fixture
def q() -> Queue:
    return Queue("hooks", connection=fakeredis.FakeRedis(), is_async=True)


@pytest.fixture
def trickle_checks(monkeypatch) -> list[bool]:
    """One entry each time maintenance reaches the trickle check."""
    calls: list[bool] = []
    monkeypatch.setattr(
        followups, "maybe_start_trickle", lambda queue, now=None: calls.append(True)
    )
    return calls


def test_rqs_work_loop_runs_our_maintenance(q, trickle_checks):
    # An empty queue in burst mode: RQ's loop runs maintenance once (it's due on startup),
    # finds nothing to do and returns. No job, so nothing forks.
    TerminatorWorker([q], connection=q.connection).work(burst=True, with_scheduler=False)
    assert trickle_checks, "RQ's work loop no longer calls run_maintenance_tasks"


# The test process has threads (testcontainers); the worker forks as RQ always has.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_rqs_monitor_loop_runs_our_maintenance_while_a_job_runs(q, monkeypatch):
    """While a forked job runs, RQ's monitor loop wakes every job_monitoring_interval and calls
    maintain_heartbeats, whose override also runs maintenance when it's due."""
    worker = TerminatorWorker(
        [q], connection=q.connection, job_monitoring_interval=1, maintenance_interval=0
    )
    horse_running: list[bool] = []

    def check(queue, now=None):
        # RQ's horse_pid: the forked work horse's pid while it runs, 0 otherwise.
        horse_running.append(worker.horse_pid != 0)

    monkeypatch.setattr(followups, "maybe_start_trickle", check)
    enqueue(q, slow)
    worker.work(burst=True, with_scheduler=False)
    # On startup and after the job (no horse), and from the heartbeats while `slow` ran (3 s,
    # a heartbeat a second). The horse's own Redis writes are lost under fakeredis, so the
    # job's outcome here says nothing; only that maintenance ran during it.
    assert any(horse_running), "RQ's monitor loop no longer calls maintain_heartbeats"
    assert not all(horse_running)  # the startup run, with no job, is seen too
