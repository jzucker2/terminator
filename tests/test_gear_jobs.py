"""Gear jobs: one gear fetched from Strava, queued after an edit moves an activity between gear
(both pairs' distances change on Strava) and after a Strava webhook event; their results, the
rate limit they share with details jobs, and their counts. Strava is FakeStrava."""

from types import SimpleNamespace

import pytest
from sqlmodel import delete, select
from stravalib import exc

from app.core import counters
from app.core.db import sync_session
from app.models import StravaAccount, StravaGear, User
from app.services import strava
from app.worker import followups, jobs
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_counters import count
from tests.test_details_jobs import async_queue  # noqa: F401 (fixture)
from tests.test_edit import _headers
from tests.test_rename import _activity, _allow_edits
from tests.test_strava import _event
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(2, days_ago=1, name="Morning Run", gear_id="g1"),
            make_activity(3, days_ago=3, name="Easy Run", gear_id="g2"),
        ]
    )
    f.gear = {"g1": make_gear("g1", name="Old pair"), "g2": make_gear("g2", name="New pair")}
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


def _gear_calls(fake: FakeStrava) -> list[str]:
    return [c[1] for c in fake.calls if c[0] == "get_gear"]


def _distance(gear_id: str) -> float:
    with sync_session() as s:
        return s.exec(select(StravaGear).where(StravaGear.strava_id == gear_id)).one().distance_m


def _user_id():
    with sync_session() as s:
        return s.exec(select(User)).one().id


async def test_moving_an_activity_refetches_both_gear(linked, fake, queue):
    _allow_edits()
    fake.detail_extra = {"gear_id": "g1"}
    fake.calls.clear()
    fake.gear["g1"]["distance"] = 100.0  # what Strava says once the run moved off
    fake.gear["g2"]["distance"] = 900.0
    r = await linked.patch(
        f"{API}/activities/{_activity(2).id}",
        headers=await _headers(linked),
        json={"gear_id": "g2"},
    )
    assert r.status_code == 200, r.text
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]  # in jobs (the test queue runs them)
    assert (_distance("g1"), _distance("g2")) == (100.0, 900.0)
    assert count(queue.connection, counters.GEAR_FETCHES, result="fetched") == 2

    # The GUI's edit form does the same.
    fake.calls.clear()
    fake.detail_extra = {"gear_id": "g2"}
    r = await linked.post(
        f"/activities/{_activity(2).id}/edit", data={"gear_id": "g1", "csrf": csrf(linked)}
    )
    assert r.status_code == 303
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]


async def test_an_edit_that_keeps_the_gear_fetches_none(linked, fake):
    _allow_edits()
    fake.detail_extra = {"gear_id": "g1"}
    fake.calls.clear()
    r = await linked.patch(
        f"{API}/activities/{_activity(2).id}",
        headers=await _headers(linked),
        json={"sport_type": "TrailRun", "gear_id": "g1"},
    )
    assert r.status_code == 200, r.text
    assert _gear_calls(fake) == []


async def test_a_webhook_event_queues_its_gear(linked, fake, queue):
    fake.activities.append(make_activity(5, days_ago=0, gear_id="g3"))
    fake.gear["g3"] = make_gear("g3", name="Racers")
    fake.calls.clear()
    jobs.handle_strava_event(_event(aspect_type="create", object_id=5))
    assert _gear_calls(fake) == ["g3"]
    job = queue.fetch_job(followups.gear_job_id(_user_id(), "g3"))
    assert job is not None and job.return_value() == "fetched"
    assert jobs.describe(job.func_name) == ("strava", "gear")


async def test_gear_job_results(linked, fake, queue):
    user = str(_user_id())
    fake.gear.pop("g2")
    assert followups.fetch_gear(user, "g2") == "gone"
    with sync_session() as s:
        gone = s.exec(select(StravaGear).where(StravaGear.strava_id == "g2")).one()
        assert gone.deleted_in_strava
    fake.gear_error = exc.AccessUnauthorized("401 Unauthorized")
    assert followups.fetch_gear(user, "g1") == "revoked"
    fake.gear_error = None
    with sync_session() as s:
        row = s.exec(select(User)).one()
        row.is_active = False
        s.add(row)
        s.commit()
    fake.calls.clear()
    assert followups.fetch_gear(user, "g1") == "inactive"
    with sync_session() as s:
        row = s.exec(select(User)).one()
        row.is_active = True
        s.add(row)
        s.exec(delete(StravaAccount))  # type: ignore[call-overload]
        s.commit()
    assert followups.fetch_gear(user, "g1") == "not_linked"
    assert _gear_calls(fake) == []  # neither asked Strava
    redis = queue.connection
    for result in ("gone", "revoked", "inactive", "not_linked"):
        assert count(redis, counters.GEAR_FETCHES, result=result) == 1, result


async def test_a_rate_limited_gear_job_pauses_strava_jobs(linked, fake, queue):
    user = str(_user_id())
    fake.gear_error = exc.Fault("429 Client Error", response=SimpleNamespace(status_code=429))
    with pytest.raises(strava.DetailsRateLimitedError):
        followups.fetch_gear(user, "g1")
    assert queue.connection.ttl(followups.DETAILS_PAUSE_KEY) > 0
    fake.gear_error = None
    fake.calls.clear()
    with pytest.raises(followups.DetailsPausedError):  # without asking Strava
        followups.fetch_gear(user, "g2")
    assert _gear_calls(fake) == []
    redis = queue.connection
    assert count(redis, counters.GEAR_FETCHES, result="rate_limited") == 1
    assert count(redis, counters.GEAR_FETCHES, result="paused") == 1


async def test_other_strava_failures_raise_to_be_retried(linked, fake, queue):
    fake.gear_error = exc.Fault("500 Server Error")
    with pytest.raises(exc.Fault):
        followups.fetch_gear(str(_user_id()), "g1")
    assert count(queue.connection, counters.GEAR_FETCHES, result="error") == 1


# --- Refreshing by hand --------------------------------------------------------------------


async def test_the_buttons_refresh_gear_and_the_jobs_are_listed(linked, fake):
    fake.calls.clear()
    fake.gear["g1"]["distance"] = 123.0
    r = await linked.post("/integrations/strava/gear", data={"csrf": csrf(linked)})
    assert r.headers["location"] == "/integrations?msg=gear_refresh_queued"
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]
    assert _distance("g1") == 123.0
    page = (await linked.get("/integrations")).text
    assert "Refresh gear" in page
    assert "<td>Gear</td>" in page  # in Recent jobs, by its title

    fake.calls.clear()
    r = await linked.post("/gear/refresh", data={"csrf": csrf(linked)})
    assert r.headers["location"] == "/gear?msg=gear_refresh_queued"
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]
    assert "/gear/refresh" in (await linked.get("/gear")).text

    fake.calls.clear()
    r = await linked.post("/gear/g2/refresh", data={"csrf": csrf(linked)})
    assert r.headers["location"] == "/gear/g2?msg=gear_refresh_queued"
    assert _gear_calls(fake) == ["g2"]
    assert "/gear/g2/refresh" in (await linked.get("/gear/g2")).text
    r = await linked.post("/gear/g999/refresh", data={"csrf": csrf(linked)})
    assert r.status_code == 404


async def test_the_api_refreshes_gear(linked, fake, async_queue):
    headers = await _headers(linked)
    r = await linked.post(f"{API}/gear/refresh", headers=headers)
    assert r.status_code == 202 and r.json() == {"queued": 2, "already_queued": 0}
    # Pending still (nothing runs this queue): not asked for twice.
    r = await linked.post(f"{API}/gear/g1/refresh", headers=headers)
    assert r.json() == {"queued": 0, "already_queued": 1}
    listed = (await linked.get(f"{API}/jobs", headers=headers)).json()
    assert listed["by_kind"].get("gear") == 2, listed
    assert (await linked.post(f"{API}/gear/g999/refresh", headers=headers)).status_code == 404


async def test_refreshing_needs_strava(client, fake):
    await signup(client)
    headers = await _headers(client)
    r = await client.post(f"{API}/gear/refresh", headers=headers)
    assert r.status_code == 409
    r = await client.post("/gear/refresh", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/gear?msg=not_linked"


async def test_a_refresh_during_a_running_job_queues_one_after_it(linked, fake, async_queue):
    from rq.job import JobStatus

    user = _user_id()
    assert followups.queue_gear(user, ["g1"], async_queue) == 1
    first = async_queue.fetch_job(followups.gear_job_id(user, "g1"))
    assert followups.queue_gear(user, ["g1"], async_queue) == 0  # still waiting: enough
    first.set_status(JobStatus.STARTED)  # running: it may have asked Strava already
    assert followups.queue_gear(user, ["g1"], async_queue) == 1
    again = async_queue.fetch_job(followups.gear_job_id(user, "g1") + "-again")
    # Waiting behind the running one (gear jobs run one at a time).
    assert again is not None and again.get_status() in (JobStatus.QUEUED, JobStatus.RATE_LIMITED)
    assert followups.queue_gear(user, ["g1"], async_queue) == 0  # one waits after it already
    assert jobs.describe(again.func_name) == ("strava", "gear")
