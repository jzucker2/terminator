"""One queued or running Strava sync per user.

These tests use an async fakeredis queue, so jobs stay queued until a SimpleWorker runs them
in-process. (The default test queue runs jobs inline, so nothing is ever "still queued".)
"""

import asyncio

import fakeredis
import pytest
from rq import Queue, SimpleWorker
from rq.job import Job

from app.services import strava
from app.worker import jobs
from app.worker.queue import CLAIM_TTL_S, enqueue, enqueue_once, get_queue
from tests.fakes import FakeStrava, make_activity
from tests.test_strava import _link

SYNC_URL = "/api/v1/strava/sync"


def noop() -> str:
    return "ok"


def boom() -> None:
    raise RuntimeError("boom")


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(activities=[make_activity(1), make_activity(2)])
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
def async_queue(app, queue) -> Queue:
    """Replaces the inline test queue (requested first, so this override wins)."""
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    return q


def run_jobs(q: Queue) -> None:
    SimpleWorker([q], connection=q.connection).work(burst=True)


# --- enqueue_once ---------------------------------------------------------------------


def test_second_call_returns_active_job(async_queue):
    first = enqueue_once(async_queue, "k", noop)
    second = enqueue_once(async_queue, "k", noop)
    assert first.created and not second.created
    assert second.job_id == first.job_id
    assert second.status == "queued"
    assert async_queue.count == 1


def test_finished_job_frees_the_claim(async_queue):
    first = enqueue_once(async_queue, "k", noop)
    run_jobs(async_queue)
    second = enqueue_once(async_queue, "k", noop)
    assert second.created and second.job_id != first.job_id


def test_failed_job_frees_the_claim(async_queue):
    first = enqueue_once(async_queue, "k", boom)
    run_jobs(async_queue)
    assert Job.fetch(first.job_id, connection=async_queue.connection).is_failed
    assert enqueue_once(async_queue, "k", boom).created


def test_fresh_claim_without_job_counts_as_being_enqueued(async_queue):
    # Another request claimed the key and hasn't enqueued its job yet.
    async_queue.connection.set("k", "in-flight", ex=CLAIM_TTL_S)
    result = enqueue_once(async_queue, "k", noop)
    assert not result.created
    assert (result.job_id, result.status) == ("in-flight", "queued")


def test_old_claim_without_job_is_replaced(async_queue):
    # The job expired or was lost long ago; the claim must not block forever.
    async_queue.connection.set("k", "lost", ex=CLAIM_TTL_S - 60)
    result = enqueue_once(async_queue, "k", noop)
    assert result.created and result.job_id != "lost"
    assert async_queue.connection.get("k").decode() == result.job_id


def test_replace_always_enqueues_and_takes_the_claim(async_queue):
    first = enqueue_once(async_queue, "k", noop)
    second = enqueue_once(async_queue, "k", noop, replace=True)
    assert second.created and second.job_id != first.job_id
    assert enqueue_once(async_queue, "k", noop).job_id == second.job_id


def test_other_keys_are_independent(async_queue):
    assert enqueue_once(async_queue, "a", noop).created
    assert enqueue_once(async_queue, "b", noop).created


def test_plain_enqueue_ignores_claims(async_queue):
    enqueue_once(async_queue, "k", noop)
    enqueue(async_queue, noop)
    assert async_queue.count == 2


# --- POST /strava/sync ----------------------------------------------------------------


async def test_sync_reuses_the_link_backfill(client, auth_headers, fake, async_queue):
    linked = await _link(client, auth_headers, fake)
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.status_code == 202
    body = r.json()
    assert body == {"job_id": linked["sync_job_id"], "status": "queued", "already_queued": True}
    assert async_queue.count == 1


async def test_sync_after_finish_queues_a_new_job(client, auth_headers, fake, async_queue):
    linked = await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    r = await client.post(SYNC_URL, headers=auth_headers)
    body = r.json()
    assert body["already_queued"] is False
    assert body["job_id"] != linked["sync_job_id"]
    # A full sync requested while that one is queued gets the same job back.
    r = await client.post(SYNC_URL, headers=auth_headers, params={"full": "true"})
    assert r.json()["job_id"] == body["job_id"]
    assert r.json()["already_queued"] is True


async def test_concurrent_syncs_queue_one_job(client, auth_headers, fake, async_queue):
    await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    responses = await asyncio.gather(
        *(client.post(SYNC_URL, headers=auth_headers) for _ in range(5))
    )
    bodies = [r.json() for r in responses]
    assert len({b["job_id"] for b in bodies}) == 1
    assert sum(not b["already_queued"] for b in bodies) == 1
    assert async_queue.count == 1


async def test_relink_queues_a_new_backfill(client, auth_headers, fake, async_queue):
    first = await _link(client, auth_headers, fake)
    second = await _link(client, auth_headers, fake)
    assert second["sync_job_id"] != first["sync_job_id"]
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.json()["job_id"] == second["sync_job_id"]


async def test_users_sync_independently(client, auth_headers, fake, async_queue):
    await _link(client, auth_headers, fake)
    key = jobs.strava_sync_key
    # Another user's claim doesn't affect this one.
    async_queue.connection.set(key("someone-else"), "x", ex=CLAIM_TTL_S)
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.json()["job_id"] != "x"


async def test_queued_sync_runs(client, auth_headers, fake, async_queue):
    linked = await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    job = Job.fetch(linked["sync_job_id"], connection=async_queue.connection)
    assert job.is_finished
    assert job.return_value()["synced"] == 2
