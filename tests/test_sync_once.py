"""One queued or running Strava sync per user.

These tests use an async fakeredis queue, so jobs stay queued until a SimpleWorker runs them
in-process. (The default test queue runs jobs inline, so nothing is ever "still queued".)
"""

import asyncio

import fakeredis
import pytest
from rq import Queue, SimpleWorker
from rq.job import Job
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaAccount, User
from app.services import strava
from app.worker import jobs
from app.worker.queue import CLAIM_GRACE_S, enqueue, enqueue_once, get_queue
from tests.fakes import FakeStrava, make_activity
from tests.test_strava import WEBHOOK, _link, _register
from tests.test_web import make_superuser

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


def _user_id_of(headers) -> str:
    with sync_session() as s:
        return str(s.exec(select(User)).first().id)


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
    async_queue.connection.set("k", "in-flight", ex=CLAIM_GRACE_S)
    result = enqueue_once(async_queue, "k", noop)
    assert not result.created
    assert (result.job_id, result.status) == ("in-flight", "queued")


@pytest.mark.parametrize("expiry", [None, 12 * 3600], ids=["no-expiry", "old-12h-claim"])
def test_claim_whose_job_is_gone_is_replaced(async_queue, expiry):
    # The job expired or was lost; the claim must not block forever. (Claims made before
    # claims lost their expiry had a 12 h one; those must not count as "being enqueued".)
    async_queue.connection.set("k", "lost", ex=expiry)
    result = enqueue_once(async_queue, "k", noop)
    assert result.created and result.job_id != "lost"
    assert async_queue.connection.get("k").decode() == result.job_id


def test_claim_lasts_as_long_as_its_job(async_queue):
    first = enqueue_once(async_queue, "k", noop)
    assert async_queue.connection.ttl("k") == -1  # no expiry once the job exists
    replaced = enqueue_once(async_queue, "k", noop, replace=True)
    assert async_queue.connection.ttl("k") == -1
    assert replaced.job_id != first.job_id


def test_claim_of_a_caller_that_died_before_enqueueing_expires(async_queue):
    # The claim was taken but the job never enqueued: it only has the grace expiry...
    async_queue.connection.set("k", "never-enqueued", ex=CLAIM_GRACE_S)
    assert not enqueue_once(async_queue, "k", noop).created
    # ...so once that passes (simulated), a new job can be queued.
    async_queue.connection.delete("k")
    assert enqueue_once(async_queue, "k", noop).created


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
    assert body == {
        "job_id": linked["sync_job_id"],
        "status": "queued",
        "already_queued": True,
        "full": True,  # the link's backfill
    }
    assert async_queue.count == 1


async def test_sync_after_finish_queues_a_new_job(client, auth_headers, fake, async_queue):
    make_superuser()  # full syncs are theirs only
    linked = await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    r = await client.post(SYNC_URL, headers=auth_headers)
    body = r.json()
    assert body["already_queued"] is False
    assert body["job_id"] != linked["sync_job_id"]
    # A full sync requested while that one is queued gets the same job back, and is told
    # it isn't a full one.
    r = await client.post(SYNC_URL, headers=auth_headers, params={"full": "true"})
    assert r.json()["job_id"] == body["job_id"]
    assert r.json()["already_queued"] is True and r.json()["full"] is False


async def test_a_sync_says_whether_it_gets_everything(client, auth_headers, fake, async_queue):
    """`full` in POST /strava/sync's answer and GET /jobs/{id}: what the job does, which the
    phone app shows ("getting everything" or not), whatever was asked."""
    make_superuser()
    linked = await _link(client, auth_headers, fake)
    job_url = f"/api/v1/jobs/{linked['sync_job_id']}"
    assert (await client.get(job_url, headers=auth_headers)).json()["full"] is True
    run_jobs(async_queue)
    assert (await client.get(job_url, headers=auth_headers)).json()["full"] is True

    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.json()["full"] is False and r.json()["already_queued"] is False
    run_jobs(async_queue)
    r = await client.post(SYNC_URL, headers=auth_headers, params={"full": "true"})
    assert r.json()["full"] is True and r.json()["already_queued"] is False
    run_jobs(async_queue)

    # Not asked for, but full: the account has no completed sync (a backfill that never
    # finished). Once it has run, it still says so, though the account now has one.
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        account.last_synced_at = None
        s.add(account)
        s.commit()
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.json()["full"] is True
    run_jobs(async_queue)
    job_url = f"/api/v1/jobs/{r.json()['job_id']}"
    assert (await client.get(job_url, headers=auth_headers)).json()["full"] is True

    # Other jobs say nothing.
    other = enqueue(async_queue, noop, user_id=_user_id_of(auth_headers))
    body = (await client.get(f"/api/v1/jobs/{other.id}", headers=auth_headers)).json()
    assert body["full"] is None


async def test_a_full_sync_is_for_superusers_only(client, auth_headers, fake, async_queue):
    """A full sync can take hours of Strava's shared rate limit, so only the server's admins
    may ask for one; anyone may sync what's recent. The phone app reads `is_superuser` to know
    whether to offer it."""
    await _link(client, auth_headers, fake)  # linking's own first sync is full, for everyone
    assert async_queue.count == 1
    run_jobs(async_queue)
    me = (await client.get("/api/v1/users/me", headers=auth_headers)).json()
    assert me["is_superuser"] is False

    r = await client.post(SYNC_URL, headers=auth_headers, params={"full": "true"})
    assert (r.status_code, r.json()["detail"]) == (403, "Requires a superuser")
    assert async_queue.count == 0  # nothing queued
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.status_code == 202 and r.json()["already_queued"] is False
    run_jobs(async_queue)

    make_superuser()
    me = (await client.get("/api/v1/users/me", headers=auth_headers)).json()
    assert me["is_superuser"] is True
    r = await client.post(SYNC_URL, headers=auth_headers, params={"full": "true"})
    assert r.status_code == 202
    job = Job.fetch(r.json()["job_id"], connection=async_queue.connection)
    assert job.args[1] is True  # full


async def test_a_finished_sync_without_the_record_says_what_its_result_does(
    client, auth_headers, fake, async_queue
):
    """A sync finished by a version that didn't record `full` when it started (a deploy
    between the two): its result says, though the account now has a completed sync."""
    await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    with sync_session() as s:  # no completed sync: the next is full, though not asked to be
        account = s.exec(select(StravaAccount)).one()
        account.last_synced_at = None
        s.add(account)
        s.commit()
    r = await client.post(SYNC_URL, headers=auth_headers)
    run_jobs(async_queue)
    job = Job.fetch(r.json()["job_id"], connection=async_queue.connection)
    del job.meta[jobs.SYNC_FULL_META]
    job.save_meta()
    r = await client.get(f"/api/v1/jobs/{job.id}", headers=auth_headers)
    assert r.json()["full"] is True


async def test_a_retry_keeps_a_sync_full(client, auth_headers, fake, async_queue, monkeypatch):
    """The first attempt of a first sync completed, and the worker died before RQ heard: the
    retry is incremental (the account has a completed sync), but the job got everything."""
    await _link(client, auth_headers, fake)
    run_jobs(async_queue)  # the account now has a completed sync

    class Attempt:
        id = "retried-sync"

        def __init__(self) -> None:
            self.meta: dict = {jobs.SYNC_FULL_META: True}  # the first attempt's

        def save_meta(self) -> None:
            pass

    attempt = Attempt()
    monkeypatch.setattr(jobs, "get_current_job", lambda: attempt)
    announced = []
    monkeypatch.setattr(jobs.followups, "queue_sync_done", lambda *args: announced.append(args[3]))
    # The user started it (notify): its "sync done" says it got everything, as the job does.
    result = jobs.sync_strava_activities(_user_id_of(auth_headers), False, True)
    assert result["full"] is False  # what this attempt did
    assert attempt.meta[jobs.SYNC_FULL_META] is True
    assert announced == [True]


async def test_a_sync_still_being_queued_answers_without_full(
    client, auth_headers, fake, async_queue
):
    """Another request has claimed the user's sync and not queued its job yet: the answer is
    that job (already_queued), with `full` unknown (null) rather than an error."""
    await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    key = jobs.strava_sync_key(_user_id_of(auth_headers))
    async_queue.connection.set(key, "in-flight", ex=CLAIM_GRACE_S)
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.status_code == 202
    assert r.json() == {
        "job_id": "in-flight",
        "status": "queued",
        "already_queued": True,
        "full": None,
    }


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
    async_queue.connection.set(key("someone-else"), "x")
    r = await client.post(SYNC_URL, headers=auth_headers)
    assert r.json()["job_id"] != "x"


async def test_queued_sync_runs(client, auth_headers, fake, async_queue):
    linked = await _link(client, auth_headers, fake)
    run_jobs(async_queue)
    job = Job.fetch(linked["sync_job_id"], connection=async_queue.connection)
    assert job.is_finished
    assert job.return_value()["synced"] == 2


# --- One sync at a time across the whole app ------------------------------------------


async def _link_second_user(client, fake) -> tuple[dict[str, str], dict]:
    headers = await _register(client, "second@example.com")
    fake.athlete_id = 222  # a different Strava athlete
    return headers, await _link(client, headers, fake)


def _status(q: Queue, job_id: str) -> str:
    return Job.fetch(job_id, connection=q.connection).get_status().value


async def test_second_users_sync_waits_its_turn(client, auth_headers, fake, async_queue):
    first = await _link(client, auth_headers, fake)
    other, second = await _link_second_user(client, fake)
    assert _status(async_queue, first["sync_job_id"]) == "queued"
    assert _status(async_queue, second["sync_job_id"]) == "rate_limited"
    assert async_queue.count == 1  # only the first is on the queue

    # Asking again returns the waiting job: it counts as this user's sync.
    r = await client.post(SYNC_URL, headers=other)
    body = r.json()
    assert body["job_id"] == second["sync_job_id"]
    assert (body["status"], body["already_queued"]) == ("rate_limited", True)

    # The worker runs them in turn; the second starts once the first frees its slot.
    run_jobs(async_queue)
    for linked in (first, second):
        job = Job.fetch(linked["sync_job_id"], connection=async_queue.connection)
        assert job.is_finished
        assert job.return_value()["synced"] == 2


async def test_waiting_sync_keeps_its_claim(client, auth_headers, fake, async_queue):
    # A sync can wait for a slot longer than any fixed expiry, so its claim has none, and
    # the user still gets the waiting job back rather than a second sync.
    await _link(client, auth_headers, fake)
    other, second = await _link_second_user(client, fake)
    claim = jobs.strava_sync_key(
        Job.fetch(second["sync_job_id"], connection=async_queue.connection).args[0]
    )
    assert async_queue.connection.ttl(claim) == -1
    for _ in range(3):
        r = await client.post(SYNC_URL, headers=other)
        assert r.json()["job_id"] == second["sync_job_id"]
    assert len(async_queue.get_job_ids()) == 1  # still only the first user's sync queued


async def test_failed_sync_frees_its_slot(client, auth_headers, fake, async_queue, monkeypatch):
    first = await _link(client, auth_headers, fake)
    _, second = await _link_second_user(client, fake)
    failing_user = Job.fetch(first["sync_job_id"], connection=async_queue.connection).args[0]
    real_sync = strava.sync_activities

    def sync_failing_for_first(session, user_id, full=False, on_new=None):
        if str(user_id) == failing_user:
            raise RuntimeError("Strava is down")
        return real_sync(session, user_id, full=full, on_new=on_new)

    monkeypatch.setattr(strava, "sync_activities", sync_failing_for_first)
    run_jobs(async_queue)
    # Waiting to be retried (jobs.SYNC_RETRY), without holding the slot meanwhile.
    assert _status(async_queue, first["sync_job_id"]) == "scheduled"
    assert _status(async_queue, second["sync_job_id"]) == "finished"


async def test_concurrency_setting_allows_more(
    client, auth_headers, fake, async_queue, monkeypatch
):
    monkeypatch.setattr(get_settings(), "strava_sync_concurrency", 2)
    first = await _link(client, auth_headers, fake)
    _, second = await _link_second_user(client, fake)
    assert _status(async_queue, first["sync_job_id"]) == "queued"
    assert _status(async_queue, second["sync_job_id"]) == "queued"


async def test_jobs_lists_waiting_syncs(client, auth_headers, fake, async_queue):
    await _link(client, auth_headers, fake)
    other, second = await _link_second_user(client, fake)
    r = await client.get("/api/v1/jobs", headers=other)
    body = r.json()
    assert body["by_status"] == {"rate_limited": 1}
    assert body["items"][0]["job_id"] == second["sync_job_id"]
    r = await client.get("/api/v1/jobs", headers=other, params={"status": "rate_limited"})
    assert r.json()["total"] == 1


async def test_webhook_events_are_not_held_back(client, auth_headers, fake, async_queue):
    await _link(client, auth_headers, fake)
    await _link_second_user(client, fake)  # waiting behind the first sync
    event = {
        "object_type": "activity",
        "aspect_type": "create",
        "object_id": 555,
        "owner_id": 222,
        "subscription_id": 1,
        "event_time": 1700000000,
        "updates": {},
    }
    r = await client.post(WEBHOOK, json=event)
    assert r.status_code == 200
    statuses = sorted(_status(async_queue, job_id) for job_id in async_queue.get_job_ids())
    assert statuses == ["queued", "queued"]  # the first sync and the webhook event


def _has_retry(q: Queue, job_id: str, retry) -> bool:
    job = Job.fetch(job_id, connection=q.connection)
    return job.retries_left == retry.max and job.retry_intervals == retry.intervals


async def test_syncs_and_webhook_events_are_queued_with_retries(
    client, auth_headers, fake, async_queue
):
    """Every way a sync or webhook event is queued attaches its Retry, so an interrupted or
    failed one runs again (see test_job_recovery.py for what then happens)."""
    body = await _link(client, auth_headers, fake)  # the link's backfill
    assert _has_retry(async_queue, body["sync_job_id"], jobs.SYNC_RETRY)
    run_jobs(async_queue)

    r = await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert _has_retry(async_queue, r.json()["job_id"], jobs.SYNC_RETRY)
    run_jobs(async_queue)

    event = {
        "object_type": "activity",
        "aspect_type": "create",
        "object_id": 555,
        "owner_id": fake.athlete_id,
        "subscription_id": 1,
        "event_time": 1700000000,
        "updates": {},
    }
    assert (await client.post(WEBHOOK, json=event)).status_code == 200
    [event_job] = [j for j in async_queue.get_jobs() if j.func_name.endswith("handle_strava_event")]
    assert _has_retry(async_queue, event_job.id, jobs.WEBHOOK_RETRY)
