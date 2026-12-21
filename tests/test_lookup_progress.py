"""Following "Look up missing" (#127): GET /activities/conditions/lookup-missing says where the
lookups the user's last press queued have got to, and how many found a reading. The sources are
the fakes in tests/test_conditions.py; nothing calls NWS, AirNow or Open-Meteo."""

from datetime import timedelta

import fakeredis
import pytest
from rq import Queue

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import User
from app.worker import followups
from app.worker.queue import get_queue
from tests.test_activities import _add, _user_id
from tests.test_conditions import (  # noqa: F401 (fixtures)
    NOW,
    START,
    WHERE,
    _opt_in,
    redis,
    sources,
)
from tests.test_sync_once import run_jobs

API = "/api/v1/activities/conditions/lookup-missing"


@pytest.fixture
def held(app, sources, monkeypatch) -> Queue:
    """A queue that keeps jobs until `run_jobs`, for the API and for jobs queueing lookups."""
    q = Queue("test-held", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    monkeypatch.setattr(followups, "get_queue", lambda: q)
    return q


async def _progress(client, headers, status: int = 200) -> dict:
    r = await client.get(API, headers=headers)
    assert r.status_code == status, r.text
    return r.json()


async def test_nothing_asked_for_yet(client, auth_headers):
    await _progress(client, auth_headers, 404)


async def test_what_a_press_found(client, auth_headers, sources):
    """Lookups run at once on the test queue: done, with what each kind found."""
    _opt_in()
    uid = _user_id()
    _add(uid, 1, START, **WHERE)
    _add(uid, 2, START, **WHERE)
    sources.air = []  # AirNow has nothing nearby
    r = await client.post(API, headers=auth_headers)
    assert r.status_code == 202
    got = await _progress(client, auth_headers)
    assert got["done"] is True and got["queueing"] is False and got["asked_at"]
    assert (got["lookups"], got["finished"], got["waiting"], got["failed"]) == (4, 4, 0, 0)
    assert got["found"] == 2
    assert got["by_kind"] == {
        "weather": {"lookups": 2, "found": 2},
        "air_quality": {"lookups": 2, "found": 0},
    }


async def test_lookups_still_waiting(client, auth_headers, held):
    """Queued but not run yet: waiting, not done; once they run, finished and found."""
    _opt_in()
    _add(_user_id(), 1, START, **WHERE)
    r = await client.post(API, headers=auth_headers)
    assert r.status_code == 202
    # The press itself hasn't run: being queued.
    queueing = await _progress(client, auth_headers)
    assert queueing["queueing"] is True and queueing["done"] is False
    assert queueing["asked_at"] is None and queueing["lookups"] == 0

    followups.lookup_missing(str(_user_id()))  # the press runs (its job still in the queue)
    waiting = await _progress(client, auth_headers)
    assert (waiting["lookups"], waiting["waiting"], waiting["found"]) == (2, 2, 0)
    assert waiting["done"] is False

    run_jobs(held)
    done = await _progress(client, auth_headers)
    assert done["done"] is True and done["queueing"] is False
    assert (done["finished"], done["found"]) == (2, 2)


async def test_a_later_press_keeps_what_still_waits(client, auth_headers, held):
    """A press that finds nothing new still counts the last one's lookups that wait."""
    _opt_in()
    uid = _user_id()
    _add(uid, 1, START, **WHERE)
    followups.lookup_missing(str(uid))
    with sync_session() as s:  # nothing more to look up for a second press
        user = s.get(User, uid)
        assert user is not None
        user.look_up_weather = user.look_up_air_quality = False
        s.add(user)
        s.commit()
    assert followups.lookup_missing(str(uid))["queued"] == 0
    got = await _progress(client, auth_headers)
    assert (got["lookups"], got["waiting"], got["done"]) == (2, 2, False)


async def test_a_lookup_out_of_retries_is_failed(client, auth_headers, sources, monkeypatch):
    monkeypatch.setattr(followups, "RETRY", None)  # no retries: it fails at once
    _opt_in(air_quality=False)
    _add(_user_id(), 1, START, **WHERE)
    sources.point_status = 500  # NWS is down
    await client.post(API, headers=auth_headers)
    got = await _progress(client, auth_headers)
    assert (got["lookups"], got["failed"], got["found"], got["done"]) == (1, 1, 0, True)


async def test_admins_press_for_everyone_is_nobodys(client, auth_headers, sources):
    _opt_in()
    _add(_user_id(), 1, START, **WHERE)
    followups.lookup_missing(None)  # Admin > Weather and air quality, for everyone
    await _progress(client, auth_headers, 404)


async def test_kept_as_long_as_job_results(client, auth_headers, held, monkeypatch):
    monkeypatch.setattr(get_settings(), "job_result_ttl_s", 120)
    _opt_in()
    _add(_user_id(), 1, START, **WHERE)
    followups.lookup_missing(str(_user_id()))
    assert 0 < held.connection.ttl(followups.pressed_key(_user_id())) <= 120


def test_every_status_of_rqs_is_grouped():
    """A status RQ adds later fails here, rather than counting as finished (done too soon)."""
    from rq.job import JobStatus

    from app.services import conditions

    grouped = conditions._WAITING | {"started"} | conditions._FAILED | conditions._FINISHED
    assert {s.value for s in JobStatus} | {"gone"} == grouped


async def test_a_press_being_queued_counts_before_its_job_exists(client, auth_headers, held):
    """enqueue_once claims before the job exists: a poll then sees a press being queued, not
    404 or the last press done."""
    from app.worker.queue import CLAIM_GRACE_S

    _opt_in()
    held.connection.set(followups.missing_key(_user_id()), "not-yet", ex=CLAIM_GRACE_S)
    got = await _progress(client, auth_headers)
    assert got["queueing"] is True and got["done"] is False


async def test_a_press_that_fails_partway_keeps_what_it_queued(
    client, auth_headers, held, monkeypatch
):
    _opt_in(air_quality=False)
    uid = _user_id()
    _add(uid, 1, START, **WHERE)
    _add(uid, 2, START - timedelta(minutes=5), **WHERE)
    real = followups.queue_lookups
    calls = []

    def second_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("Redis went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(followups, "queue_lookups", second_fails)
    with pytest.raises(RuntimeError):
        followups.lookup_missing(str(uid))
    got = await _progress(client, auth_headers)
    assert (got["lookups"], got["waiting"]) == (1, 1)  # the first activity's, still to run


async def test_an_older_lookup_still_pending_from_admins_press_is_followed(
    client, auth_headers, held, monkeypatch
):
    """Admin's press marks an older activity's lookup as asked; the user's own press leaves it
    out (tried_before) but still waits for it."""
    monkeypatch.setattr(get_settings(), "airnow_history", True)
    _opt_in(weather=False)
    uid = _user_id()
    _add(uid, 1, NOW - timedelta(days=30), **WHERE)
    assert followups.lookup_missing(None)["queued"] == 1  # Admin's, for everyone
    assert followups.lookup_missing(str(uid))["tried_before"] == 1
    got = await _progress(client, auth_headers)
    assert (got["lookups"], got["waiting"], got["by_kind"]) == (
        1,
        1,
        {"air_quality": {"lookups": 1, "found": 0}},
    )


async def test_a_press_saved_but_not_queued_yet_is_queueing(client, auth_headers, held):
    """Within its grace expiry the claim's job may already be saved (`created`), not queued."""
    from rq.job import Job

    from app.worker.queue import CLAIM_GRACE_S

    _opt_in()
    job = Job.create(followups.lookup_missing, args=(str(_user_id()),), connection=held.connection)
    job.save()  # created, not queued
    held.connection.set(followups.missing_key(_user_id()), job.id, ex=CLAIM_GRACE_S)
    got = await _progress(client, auth_headers)
    assert got["queueing"] is True and got["done"] is False


def _older(monkeypatch):
    """An older activity whose air quality only a press reaches (AIRNOW_HISTORY)."""
    monkeypatch.setattr(get_settings(), "airnow_history", True)
    _opt_in(weather=False)
    return _add(_user_id(), 1, NOW - timedelta(days=30), **WHERE)


async def test_an_older_lookup_another_press_queues_meanwhile_is_followed(
    client, auth_headers, held, monkeypatch
):
    """Marked as asked by an overlapping press (Admin's) before this one started, and queued by
    it while this one ran: pending when this press is recorded, so followed."""
    from app.services import conditions

    activity = _older(monkeypatch)
    uid = _user_id()
    held.connection.set(followups.history_tried_key(activity), "1")  # the other press's mark
    real = followups._remember_press

    def other_press_queues_it_now(*args, **kwargs):
        followups.queue_lookups(held, activity, uid, [conditions.Lookup.air_quality])
        return real(*args, **kwargs)

    monkeypatch.setattr(followups, "_remember_press", other_press_queues_it_now)
    assert followups.lookup_missing(str(uid))["tried_before"] == 1
    got = await _progress(client, auth_headers)
    assert (got["lookups"], got["waiting"]) == (1, 1)


async def test_an_older_lookup_lost_in_the_mark_race_is_followed(
    client, auth_headers, held, monkeypatch
):
    """Not marked when this press read the marks, marked by another before this one could: the
    other press queues it, and this one follows it."""
    from app.services import conditions

    activity = _older(monkeypatch)
    uid = _user_id()
    monkeypatch.setattr(followups, "_tried", lambda redis, lookups: set())  # read before
    held.connection.set(followups.history_tried_key(activity), "1")  # then the other's mark
    followups.queue_lookups(held, activity, uid, [conditions.Lookup.air_quality])  # its job
    assert followups.lookup_missing(str(uid))["tried_before"] == 1  # raced
    got = await _progress(client, auth_headers)
    assert (got["lookups"], got["waiting"]) == (1, 1)
