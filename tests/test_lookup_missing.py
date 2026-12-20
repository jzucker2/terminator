"""Looking up missing weather and air quality (without Strava), and the admin Jobs page and
API: counts by kind, retrying failed jobs, checking for stuck ones."""

import threading
import time
from datetime import timedelta

import fakeredis
import pytest
from rq import Queue, SimpleWorker
from rq.job import Job

from app.core import counters
from app.core.config import get_settings
from app.models import ActivityAirQuality, ActivityWeather
from app.services import conditions, strava
from app.services import jobs as job_service
from app.worker import followups, jobs
from app.worker import queue as queue_module
from app.worker.queue import enqueue, enqueue_once, enqueue_unless_active, get_queue
from tests.test_activities import _add, _user_id
from tests.test_conditions import (  # noqa: F401 (fixtures)
    NOW,
    START,
    WHERE,
    _admin_switches,
    _opt_in,
    _rows,
    redis,
    sources,
)
from tests.test_web import csrf, make_superuser, signup

MISSING = "/api/v1/activities/conditions/lookup-missing"
ADMIN_MISSING = "/api/v1/admin/conditions/lookup-missing"


@pytest.fixture(autouse=True)
def no_strava(monkeypatch):
    """None of this may call Strava."""

    def refuse(*args, **kwargs):
        raise AssertionError("Strava was called")

    monkeypatch.setattr(strava, "new_client", refuse)


async def _headers(client) -> dict[str, str]:
    """runner@example.com's API token."""
    from tests.test_web import _api_headers

    return await _api_headers(client)


def _activities(uid):
    """One with both already, one with neither, one with only the weather, and three that
    don't qualify (too old, on a trainer, indoors)."""
    done = _add(uid, 1, START, **WHERE)
    neither = _add(uid, 2, START - timedelta(hours=3), **WHERE)
    half = _add(uid, 3, START - timedelta(hours=5), **WHERE)
    _add(uid, 4, NOW - timedelta(days=10), **WHERE)
    _add(uid, 5, START, trainer=True, **WHERE)
    _add(uid, 6, START, sport_type="Workout", **WHERE)
    followups.fetch_weather(str(done))
    followups.fetch_air_quality(str(done))
    followups.fetch_weather(str(half))
    return done, neither, half


async def test_your_missing_lookups(client, sources, queue):
    await signup(client)
    _opt_in()
    uid = _user_id()
    done, neither, half = _activities(uid)
    sources.requests.clear()

    r = await client.post(MISSING, headers=await _headers(client))
    assert r.status_code == 202 and r.json()["already_queued"] is False
    result = Job.fetch(r.json()["job_id"], connection=queue.connection).return_value()
    assert result == {
        "activities": 2,
        "queued": 3,
        "deferred": 0,
        "tried_before": 0,
    }  # neither: both; half: air quality
    weather = {w.activity_id for w in _rows(ActivityWeather)}
    air = {a.activity_id for a in _rows(ActivityAirQuality)}
    assert weather == {done, neither, half} and air == {done, neither, half}
    # Nothing asked again for what was already there.
    assert sum(p.startswith("/stations/") for p in sources.paths()) == 1
    assert sum(p.startswith("/aq/") for p in sources.paths()) == 2


@pytest.mark.parametrize(
    ("user_weather", "user_air", "admin_weather", "expect_weather", "expect_air"),
    [
        (True, True, None, True, True),
        (True, False, None, True, False),
        (False, True, None, False, True),
        (True, True, False, False, True),  # turned off for everyone
        (False, False, None, False, False),
    ],
)
async def test_only_the_sources_that_are_on(
    client, sources, user_weather, user_air, admin_weather, expect_weather, expect_air
):
    await signup(client)
    _opt_in(weather=user_weather, air_quality=user_air)
    _admin_switches(weather=admin_weather)
    run = _add(_user_id(), 1, START, **WHERE)
    await client.post(MISSING, headers=await _headers(client))
    assert len(_rows(ActivityWeather)) == int(expect_weather)
    assert len(_rows(ActivityAirQuality)) == int(expect_air)
    assert any(p.startswith("/stations/") for p in sources.paths()) is expect_weather
    assert run is not None


async def test_yours_only_and_everyones_from_admin(client, sources):
    await signup(client)
    await signup(client, "other@example.com")
    for email in ("runner@example.com", "other@example.com"):
        _opt_in(email=email)
    mine = _add(_user_id(), 1, START, **WHERE)
    theirs = _add(_user_id("other@example.com"), 2, START, **WHERE)
    headers = await _headers(client)  # runner@example.com
    await client.post(MISSING, headers=headers)
    assert {w.activity_id for w in _rows(ActivityWeather)} == {mine}

    assert (await client.post(ADMIN_MISSING, headers=headers)).status_code == 403
    make_superuser()
    r = await client.post(ADMIN_MISSING, headers=headers)
    assert r.status_code == 202
    assert {w.activity_id for w in _rows(ActivityWeather)} == {mine, theirs}


async def test_from_settings(client, sources):
    await signup(client)
    page = (await client.get("/settings")).text
    assert "/settings/conditions/missing" not in page  # nothing turned on
    _opt_in()
    page = (await client.get("/settings")).text
    assert "Look up missing weather and air quality" in page
    _add(_user_id(), 1, START, **WHERE)
    r = await client.post("/settings/conditions/missing", data={"csrf": csrf(client)})
    assert r.status_code == 303
    assert r.headers["location"] == "/settings?msg=lookups_queued#conditions"
    assert len(_rows(ActivityWeather)) == len(_rows(ActivityAirQuality)) == 1
    r = await client.post("/settings/conditions/missing", data={})  # no CSRF token
    assert r.status_code == 403


# --- Older activities' air quality (AIRNOW_HISTORY) ------------------------------------


@pytest.fixture
def history(monkeypatch):
    """AIRNOW_HISTORY on, a year back, at most `per_hour(n)` older lookups an hour."""
    settings = get_settings()
    monkeypatch.setattr(settings, "airnow_history", True)
    monkeypatch.setattr(settings, "airnow_history_days", 365)
    return lambda n: monkeypatch.setattr(settings, "airnow_history_per_hour", n)


def _look_up(user_id) -> dict[str, int]:
    return followups.lookup_missing(str(user_id))


async def test_older_activities_get_air_quality_only_with_history_on(client, sources, monkeypatch):
    await signup(client)
    _opt_in()
    uid = _user_id()
    old = _add(uid, 1, NOW - timedelta(days=100), **WHERE)
    _add(uid, 2, NOW - timedelta(days=400), **WHERE)  # over a year: never
    assert _look_up(uid) == {
        "activities": 0,
        "queued": 0,
        "deferred": 0,
        "tried_before": 0,
    }  # off by default

    monkeypatch.setattr(get_settings(), "airnow_history", True)
    assert _look_up(uid) == {"activities": 1, "queued": 1, "deferred": 0, "tried_before": 0}
    [air] = _rows(ActivityAirQuality)
    assert air.activity_id == old and air.date_observed.isoformat() == "2026-12-05"
    assert _rows(ActivityWeather) == []  # NWS keeps about a week: never asked
    assert not any(p.startswith(("/points/", "/stations/")) for p in sources.paths())
    assert "/aq/dailydata/" in sources.paths()
    assert _look_up(uid) == {
        "activities": 0,
        "queued": 0,
        "deferred": 0,
        "tried_before": 0,
    }  # found: done

    # The job checks again when it runs: turned off meanwhile, it skips.
    later = _add(uid, 3, NOW - timedelta(days=50), **WHERE)
    monkeypatch.setattr(get_settings(), "airnow_history", False)
    assert followups.fetch_air_quality(str(later)) == "skipped"


async def test_older_lookups_have_an_hourly_number(client, sources, history, clock):
    from tests.test_counters import count

    history(2)
    await signup(client)
    _opt_in()
    uid = _user_id()
    recent = _add(uid, 1, START, **WHERE)
    older = [_add(uid, 10 + d, NOW - timedelta(days=10 * d), **WHERE) for d in (1, 2, 3)]

    # Newest first: the recent one (not counted) and two older ones; the third waits.
    assert _look_up(uid) == {"activities": 4, "queued": 4, "deferred": 1, "tried_before": 0}
    assert {a.activity_id for a in _rows(ActivityAirQuality)} == {recent, *older[:2]}
    assert _look_up(uid) == {
        "activities": 1,
        "queued": 0,
        "deferred": 1,
        "tried_before": 0,
    }  # still this hour
    counter_redis = followups.counter_redis()
    assert count(counter_redis, counters.AIR_QUALITY_HISTORY, result="queued") == 2
    assert count(counter_redis, counters.AIR_QUALITY_HISTORY, result="deferred") == 2

    clock(NOW + timedelta(hours=1))  # the next hour (UTC)
    assert _look_up(uid) == {"activities": 1, "queued": 1, "deferred": 0, "tried_before": 0}
    assert {a.activity_id for a in _rows(ActivityAirQuality)} == {recent, *older}
    key = followups.history_key(NOW + timedelta(hours=1))
    assert int(counter_redis.get(key)) == 1  # what it queued, not all two it could have


async def test_settings_says_how_far_back_air_quality_reaches(client, sources, monkeypatch):
    await signup(client)
    _opt_in()
    page = (await client.get("/settings")).text
    assert "Look up missing weather and air quality" in page
    assert "Air quality reaches back" not in page  # off by default
    monkeypatch.setattr(get_settings(), "airnow_history", True)
    assert "Air quality reaches back 365 days" in (await client.get("/settings")).text
    _opt_in(air_quality=False)  # only for those who look it up
    assert "Air quality reaches back" not in (await client.get("/settings")).text


async def test_an_older_one_that_found_nothing_isnt_asked_again(client, sources, history, clock):
    """Nothing nearby (or failing for good) stores no row: without remembering it was asked,
    it would take the hour's number at every press and keep older ones waiting for ever."""
    history(1)
    await signup(client)
    _opt_in()
    uid = _user_id()
    nowhere, older = (_add(uid, n, NOW - timedelta(days=10 * n), **WHERE) for n in (1, 2))
    sources.history = []  # nothing nearby, for every day
    assert _look_up(uid) == {"activities": 2, "queued": 1, "deferred": 1, "tried_before": 0}
    asked = sources.paths().count("/aq/dailydata/")

    clock(NOW + timedelta(hours=1))
    assert _look_up(uid) == {"activities": 1, "queued": 1, "deferred": 0, "tried_before": 1}
    assert sources.paths().count("/aq/dailydata/") == asked + 1  # only the older one's
    redis = followups.counter_redis()
    for activity in (nowhere, older):
        ttl = redis.ttl(followups.history_tried_key(activity))
        assert followups.HISTORY_TRIED_TTL_S - 60 < ttl <= followups.HISTORY_TRIED_TTL_S

    clock(NOW + timedelta(hours=2))
    assert _look_up(uid) == {"activities": 0, "queued": 0, "deferred": 0, "tried_before": 2}
    redis.delete(followups.history_tried_key(nowhere))  # 30 days on: asked once more
    assert _look_up(uid) == {"activities": 1, "queued": 1, "deferred": 0, "tried_before": 1}


async def test_an_older_one_its_job_skipped_is_asked_again(client, sources, history, monkeypatch):
    """A job that didn't ask AirNow (turned off between queueing and running) leaves no mark,
    or the activity would be left out for 30 days with nothing to retry."""
    history(5)
    await signup(client)
    _opt_in()
    uid = _user_id()
    older = _add(uid, 1, NOW - timedelta(days=30), **WHERE)
    with monkeypatch.context() as m:
        m.setitem(
            followups.LOOKUP_FUNCTIONS,
            conditions.Lookup.air_quality,
            lambda session, activity_id: "skipped",
        )
        assert _look_up(uid) == {"activities": 1, "queued": 1, "deferred": 0, "tried_before": 0}
    assert followups.counter_redis().get(followups.history_tried_key(older)) is None
    assert _look_up(uid) == {"activities": 1, "queued": 1, "deferred": 0, "tried_before": 0}
    assert [a.activity_id for a in _rows(ActivityAirQuality)] == [older]


async def test_overlapping_runs_ask_about_an_older_one_once(client, sources, history, monkeypatch):
    """Another run (Admin's for everyone, say) queued it after this one read the marks."""
    history(5)
    await signup(client)
    _opt_in()
    uid = _user_id()
    older = _add(uid, 1, NOW - timedelta(days=30), **WHERE)
    redis = followups.counter_redis()
    real = followups._tried

    def read_then_other_run(r, ids):
        found = real(r, ids)
        r.set(followups.history_tried_key(older), "1")  # the other run, just now
        return found

    monkeypatch.setattr(followups, "_tried", read_then_other_run)
    assert _look_up(uid) == {"activities": 0, "queued": 0, "deferred": 0, "tried_before": 1}
    assert "/aq/dailydata/" not in sources.paths()
    assert int(redis.get(followups.history_key(NOW))) == 0  # its slot given back


async def test_what_isnt_queued_is_given_back(client, sources, history, monkeypatch):
    history(5)
    await signup(client)
    _opt_in()
    uid = _user_id()
    pending, fresh = (_add(uid, n, NOW - timedelta(days=10 * n), **WHERE) for n in (1, 2))
    real = followups.queue_lookups

    def already_pending(queue, activity_id, *args, **kwargs):
        if activity_id == pending:
            return 0, [f"air-quality-{activity_id}"]  # as when its job is still waiting
        return real(queue, activity_id, *args, **kwargs)

    monkeypatch.setattr(followups, "queue_lookups", already_pending)
    assert _look_up(uid) == {"activities": 2, "queued": 1, "deferred": 0, "tried_before": 0}
    redis = followups.counter_redis()
    assert int(redis.get(followups.history_key(NOW))) == 1  # the pending one's given back

    def broken(*args, **kwargs):
        raise RuntimeError("Redis went away")

    unlucky = _add(uid, 3, NOW - timedelta(days=40), **WHERE)
    monkeypatch.setattr(followups, "queue_lookups", broken)
    with pytest.raises(RuntimeError):
        _look_up(uid)
    assert int(redis.get(followups.history_key(NOW))) == 1  # an error spends none either
    assert redis.get(followups.history_tried_key(unlucky)) is None  # nor marks it asked
    assert fresh is not None


# --- One at a time ----------------------------------------------------------------------


@pytest.fixture
def async_queue(app, queue) -> Queue:
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    return q


async def test_one_look_up_at_a_time(client, sources, async_queue):
    await signup(client)
    headers = await _headers(client)
    first = (await client.post(MISSING, headers=headers)).json()
    second = (await client.post(MISSING, headers=headers)).json()
    assert second == {**first, "already_queued": True}
    r = await client.post("/settings/conditions/missing", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=lookups_running#conditions"


def noop(*args) -> str:
    return "ok"


def boom(*args) -> None:
    raise RuntimeError("boom")


def test_a_pending_lookup_isnt_queued_twice():
    q = Queue("lookups", connection=fakeredis.FakeRedis(), is_async=True)
    assert enqueue_unless_active(q, "weather-a1", noop) is not None
    assert enqueue_unless_active(q, "weather-a1", noop) is None  # still queued
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert enqueue_unless_active(q, "weather-a1", noop) is not None  # finished: again


def test_two_requests_at_once_queue_one_job(monkeypatch):
    """The check and the enqueue are one step: two callers at once (a button pressed twice)
    can't both find no job and both enqueue; the second gets None."""
    q = Queue("lookups", connection=fakeredis.FakeRedis(), is_async=True)
    fetch = Job.fetch

    def slow_fetch(cls, *args, **kwargs):  # widens the gap between the check and the enqueue
        time.sleep(0.2)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(Job, "fetch", classmethod(slow_fetch))
    results: list[object] = []
    threads = [
        threading.Thread(target=lambda: results.append(enqueue_unless_active(q, "push-a1", noop)))
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r is None for r in results) == [False, True]
    assert q.count == 1


def test_a_lock_left_by_a_dead_process_is_waited_out(monkeypatch):
    """A process that died holding the lock leaves it to expire; it expires before the next
    caller stops waiting, so that caller queues the job rather than failing."""
    assert queue_module.LOCK_TIMEOUT_S < queue_module.LOCK_WAIT_S
    monkeypatch.setattr(queue_module, "LOCK_WAIT_S", 2)
    q = Queue("lookups", connection=fakeredis.FakeRedis(), is_async=True)
    q.connection.set(f"{queue_module.UNLESS_ACTIVE_LOCK}push-a1", "dead", px=300)
    assert enqueue_unless_active(q, "push-a1", noop) is not None


def test_a_lease_that_runs_out_mid_enqueue_doesnt_fail_it(monkeypatch):
    """Redis slower than the lock's lease: the job queued stands, and letting go of a lock
    that's already gone isn't an error."""
    q = Queue("lookups", connection=fakeredis.FakeRedis(), is_async=True)
    monkeypatch.setattr(queue_module, "LOCK_TIMEOUT_S", 0.1)
    fetch = Job.fetch

    def slow_fetch(cls, *args, **kwargs):
        time.sleep(0.3)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(Job, "fetch", classmethod(slow_fetch))
    assert enqueue_unless_active(q, "push-a1", noop) is not None
    assert q.count == 1


def test_a_failed_lookup_runs_again_and_leaves_the_failed_list():
    q = Queue("lookups", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue_unless_active(q, "weather-a1", boom)
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert "weather-a1" in q.failed_job_registry.get_job_ids()
    assert enqueue_unless_active(q, "weather-a1", noop) is not None
    assert "weather-a1" not in q.failed_job_registry.get_job_ids()
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert Job.fetch("weather-a1", connection=q.connection).get_status() == "finished"


# --- Admin: Jobs -------------------------------------------------------------------------


async def test_admin_jobs_api(client, auth_headers):
    path = "/api/v1/admin/jobs"
    assert (await client.get(path, headers=auth_headers)).status_code == 403
    assert (await client.post(f"{path}/cleanup", headers=auth_headers)).status_code == 403
    assert (
        await client.post(f"{path}/weather/retry-failed", headers=auth_headers)
    ).status_code == 403
    make_superuser()
    kinds = {k["kind"]: k for k in (await client.get(path, headers=auth_headers)).json()}
    # Every kind, even with no jobs yet.
    assert set(kinds) >= {
        "strava_sync",
        "strava_webhook",
        "weather",
        "air_quality",
        "lookup_missing",
    }
    assert kinds["weather"] == {
        "source": "nws",
        "kind": "weather",
        "waiting": 0,
        "running": 0,
        "failed": 0,
        "finished": 0,
    }
    r = await client.post(f"{path}/cleanup", headers=auth_headers)
    assert r.json() == {"abandoned": 0}
    r = await client.post(f"{path}/nonsense/retry-failed", headers=auth_headers)
    assert r.status_code == 404


async def test_admin_clear_failed_api(client, auth_headers, queue):
    path = "/api/v1/admin/jobs"
    enqueue(queue, boom)  # the test queue runs it inline: it fails
    enqueue(queue, boom)
    assert (await client.post(f"{path}/boom/clear-failed", headers=auth_headers)).status_code == 403
    make_superuser()
    # Any kind listed, even one this release doesn't know (it can't be retried).
    r = await client.post(f"{path}/boom/clear-failed", headers=auth_headers)
    assert r.json() == {"cleared": 2}
    assert queue.failed_job_registry.get_job_ids() == []
    r = await client.post(f"{path}/weather/clear-failed", headers=auth_headers)
    assert r.json() == {"cleared": 0}


def test_kind_counts():
    q = Queue("counts", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue(q, followups.fetch_weather, "a1")
    enqueue(q, followups.fetch_weather, "a2")
    enqueue(q, boom)  # not a registered kind: listed by its function name
    SimpleWorker([q], connection=q.connection).work(burst=True)  # the weather jobs fail too
    enqueue(q, followups.fetch_weather, "a3")
    counts = {k.kind: k for k in job_service.kind_counts(q)}
    assert (counts["weather"].waiting, counts["weather"].failed) == (1, 2)
    assert counts["boom"].failed == 1 and counts["boom"].source == "other"


def test_retry_failed_lookups():
    q = Queue("retry", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue(q, boom)
    job = enqueue(q, followups.fetch_weather, "a1")
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert job_service.retry_failed(q, "weather") == 1
    assert Job.fetch(job.id, connection=q.connection).get_status() == "queued"
    assert len(q.failed_job_registry.get_job_ids()) == 1  # the other kind stays failed


def test_clear_failed():
    q = Queue("clear", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue(q, boom)  # not a registered kind
    weather = [enqueue(q, followups.fetch_weather, a) for a in ("a1", "a2")]
    SimpleWorker([q], connection=q.connection).work(burst=True)  # all three fail
    assert len(q.failed_job_registry.get_job_ids()) == 3
    assert job_service.clear_failed(q, "weather") == 2
    assert len(q.failed_job_registry.get_job_ids()) == 1  # the other kind stays
    assert not any(Job.exists(j.id, connection=q.connection) for j in weather)  # deleted
    assert {k.kind: k.failed for k in job_service.kind_counts(q)}["weather"] == 0
    assert job_service.clear_failed(q, "boom") == 1  # an old release's kind can be cleared
    assert job_service.clear_failed(q, "weather") == 0


def test_retrying_failed_syncs_keeps_one_per_user(monkeypatch):
    q = Queue("retry", connection=fakeredis.FakeRedis(), is_async=True)
    monkeypatch.setattr(strava, "sync_activities", boom)  # Strava is down
    failed = enqueue(q, jobs.sync_strava_activities, "u1", user_id="u1")  # no retries left
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert q.failed_job_registry.get_job_ids() == [failed.id]
    # The user has a sync queued already: retrying the failed one doesn't add a second.
    running = enqueue_once(q, jobs.strava_sync_key("u1"), noop, user_id="u1")
    assert job_service.retry_failed(q, "strava_sync") == 1
    assert q.failed_job_registry.get_job_ids() == []
    assert q.get_job_ids() == [running.job_id]
    # Without one, the retry is that user's sync (through the same claim).
    SimpleWorker([q], connection=q.connection).work(burst=True)
    failed = enqueue(q, jobs.sync_strava_activities, "u1", user_id="u1")
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert job_service.retry_failed(q, "strava_sync") == 1
    claimed = q.connection.get(jobs.strava_sync_key("u1")).decode()
    assert q.get_job_ids() == [claimed]
    assert Job.fetch(claimed, connection=q.connection).args == ("u1",)


async def test_admin_jobs_page(client, sources):
    await signup(client)
    assert (await client.get("/admin/jobs")).status_code == 403
    make_superuser()
    page = (await client.get("/admin/jobs")).text
    for title in ("Strava syncs", "Weather", "Air quality", "Look up missing"):
        assert f"<h2>{title}</h2>" in page
    assert "Check for stuck jobs now" in page
    assert 'aria-current="page">Jobs</a>' in page
    assert "Retry failed" not in page  # nothing failed

    r = await client.post("/admin/jobs/cleanup", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/admin/jobs?msg=jobs_checked"
    r = await client.post("/admin/jobs/retry", data={"kind": "weather", "csrf": csrf(client)})
    assert r.headers["location"] == "/admin/jobs?msg=jobs_retried#weather"
    r = await client.post("/admin/jobs/retry", data={"kind": "nope", "csrf": csrf(client)})
    assert r.status_code == 400
    _opt_in()
    _add(_user_id(), 1, START, **WHERE)
    r = await client.post("/admin/conditions/missing", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/admin/jobs?msg=lookups_queued#lookup_missing"
    assert len(_rows(ActivityWeather)) == 1
    r = await client.post("/admin/jobs/cleanup", data={})  # no CSRF token
    assert r.status_code == 403


def test_every_kind_of_job_has_a_title_on_the_admin_page():
    from app.web.routes import JOB_TITLES

    assert set(JOB_TITLES) == {kind for _, kind in jobs.JOB_KINDS.values()}


async def test_retry_is_offered_only_for_kinds_this_release_knows(client, sources, monkeypatch):
    from app.models.job import JobKindCounts

    def counts(kind: str, source: str = "other") -> JobKindCounts:
        return JobKindCounts(source=source, kind=kind, waiting=0, running=0, failed=2, finished=0)

    # A failed job of an old release's kind can't be retried (POST answers 400): no button.
    rows = [counts("weather", "nws"), counts("app.worker.jobs.renamed_long_ago")]
    monkeypatch.setattr(job_service, "kind_counts", lambda q: rows)
    await signup(client)
    make_superuser()
    page = (await client.get("/admin/jobs")).text
    assert page.count("Retry failed") == 1
    assert 'name="kind" value="weather"' in page
    # Clearing works for any kind, the old one included.
    assert page.count("Clear failed") == 2
    assert 'name="kind" value="app.worker.jobs.renamed_long_ago"' in page
    assert 'data-confirm="Retry 2 failed jobs (Weather)?"' in page
    assert 'data-confirm="Clear 2 failed jobs (app.worker.jobs.renamed_long_ago)?"' in page
    rows[0] = counts("weather", "nws").model_copy(update={"failed": 1})
    page = (await client.get("/admin/jobs")).text
    assert 'data-confirm="Clear 1 failed job (Weather)?"' in page


async def test_clear_failed_from_the_admin_page(client, sources, queue):
    enqueue(queue, boom)  # fails inline
    await signup(client)
    data = {"kind": "boom", "csrf": csrf(client)}
    assert (await client.post("/admin/jobs/clear", data=data)).status_code == 403
    make_superuser()
    assert (await client.post("/admin/jobs/clear", data={"kind": "boom"})).status_code == 403
    r = await client.post("/admin/jobs/clear", data=data)
    assert r.headers["location"] == "/admin/jobs?msg=jobs_cleared#boom"
    assert queue.failed_job_registry.get_job_ids() == []
    assert "Failed jobs cleared." in (await client.get(r.headers["location"])).text


def test_a_lookup_queued_again_doesnt_inherit_the_old_results_expiry():
    """RQ keeps an existing key's expiry when a job id is reused: a lookup queued over a
    finished one would vanish from Redis when the old result expired, maybe before it ran."""
    q = Queue("lookups", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue_unless_active(q, "weather-a1", noop)
    SimpleWorker([q], connection=q.connection).work(burst=True)
    key = Job.fetch("weather-a1", connection=q.connection).key
    assert q.connection.ttl(key) > 0  # the finished result's expiry
    assert enqueue_unless_active(q, "weather-a1", noop) is not None
    assert q.connection.ttl(key) == -1  # a queued job never expires
    assert "weather-a1" not in q.finished_job_registry.get_job_ids()


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (7 * 86400, "7 days"),
        (86400, "1 day"),
        (12 * 3600, "12 hours"),
        (3600, "1 hour"),
        (60, "1 hour"),
    ],
)
def test_retention_reads_well(seconds, text):
    from app.web.routes import _retention

    assert _retention(seconds) == text
