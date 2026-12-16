"""Full details as jobs: a details job per activity, one for each new recent activity (which
outbound webhooks wait for), and "the last N" backfill, spaced out across everyone. Strava is
FakeStrava; webhook receivers are fake."""

import itertools
import uuid
from datetime import UTC, datetime

import fakeredis
import pytest
import requests
from rq import Queue, SimpleWorker
from rq.job import Job
from rq.registry import ScheduledJobRegistry
from sqlmodel import col, delete, select
from stravalib import exc

from app.core import counters
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaAccount, StravaActivity, User
from app.models.job import DetailsBackfill
from app.services import jobs as job_service
from app.services import strava
from app.worker import followups, jobs
from app.worker.queue import get_queue
from tests.fakes import ATHLETE_ID, FakeStrava, make_activity
from tests.test_activities import _add, _user_id
from tests.test_rename import _activity
from tests.test_web import _api_headers, csrf, link_strava, make_superuser, signup
from tests.test_webhooks import _add_hook, receiver  # noqa: F401 (fixture)

API = "/api/v1"
DETAILS = {"calories": 640.0, "description": "Hill reps"}


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=1),  # recent: gets a details job when first synced
            *(make_activity(10 + i, days_ago=10 + i) for i in range(5)),  # older: none
        ]
    )
    f.detail_extra = dict(DETAILS)
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)  # its full sync runs inline
    return client


@pytest.fixture
def async_queue(app, queue) -> Queue:
    """A queue that keeps jobs until a worker runs them (follow-ups go to it too)."""
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    return q


def _details_calls(fake: FakeStrava) -> list[int]:
    return [arg for name, arg in fake.calls if name == "get_activity"]


def _without_details() -> set[int]:
    with sync_session() as s:
        missing = col(StravaActivity.details_fetched_at).is_(None)
        return {a.strava_id for a in s.exec(select(StravaActivity).where(missing))}


# --- New activities --------------------------------------------------------------------


async def test_new_recent_activities_get_full_details(linked, fake):
    assert _details_calls(fake) == [1]  # the recent one only, not a full sync's history
    recent = _activity(1)
    assert recent.details_fetched_at is not None
    assert (recent.calories_kcal, recent.description) == (640.0, "Hill reps")
    assert _without_details() == {10, 11, 12, 13, 14}


async def test_an_activity_from_a_strava_event_gets_no_second_fetch(linked, fake):
    fake.calls.clear()
    jobs.handle_strava_event(
        {
            "object_type": "activity",
            "aspect_type": "create",
            "owner_id": ATHLETE_ID,
            "object_id": 777,
        }
    )
    assert _details_calls(fake) == [777]  # the event's own fetch was in full already
    assert _activity(777).details_fetched_at is not None


async def test_a_webhook_is_sent_with_the_new_activitys_details(linked, fake, receiver):
    await _add_hook(linked)
    fake.activities.append(make_activity(2, days_ago=0))
    jobs.sync_strava_activities(str(_user_id()))
    [sent] = receiver.bodies()
    assert sent["activity"]["strava_id"] == 2
    assert (sent["activity"]["calories_kcal"], sent["activity"]["description"]) == (
        640.0,
        "Hill reps",
    )


async def test_a_webhook_waits_for_the_details_job(
    linked,
    fake,
    async_queue,
    receiver,
    monkeypatch,
):
    await _add_hook(linked)
    monkeypatch.setattr(followups, "get_queue", lambda: async_queue)  # receiver set the inline one
    uid = _user_id()
    activity = _add(uid, 3, datetime.now(UTC))
    followups.new_activities(uid, [activity])
    [hook_id] = async_queue.deferred_job_registry.get_job_ids()
    hook = Job.fetch(hook_id, connection=async_queue.connection)
    assert hook.dependency_ids == [followups.details_job_id(activity)]
    details = Job.fetch(followups.details_job_id(activity), connection=async_queue.connection)
    assert details.retry_intervals == followups.DETAILS_RETRY.intervals


# --- The details job -------------------------------------------------------------------


async def test_the_details_job_says_what_happened(linked, fake):
    old = _activity(10).id
    assert followups.fetch_details(str(old)) == "fetched"
    assert followups.fetch_details(str(old)) == "had_details"  # no second Strava call
    assert _details_calls(fake).count(10) == 1
    assert followups.fetch_details(str(old), False) == "fetched"  # again, when asked to
    assert followups.fetch_details(str(uuid.uuid4())) == "gone"
    fake.missing.add(11)
    assert followups.fetch_details(str(_activity(11).id)) == "gone"
    with sync_session() as s:
        s.exec(delete(StravaAccount))  # type: ignore[call-overload]
        s.commit()
    assert followups.fetch_details(str(_activity(12).id)) == "not_linked"


@pytest.mark.parametrize(
    "error",
    [
        exc.RateLimitExceeded("Rate limit exceeded"),
        requests.HTTPError(response=type("R", (), {"status_code": 429})()),
    ],
)
async def test_a_rate_limited_details_job_pauses_the_rest(linked, fake, queue, error):
    def limited(activity_id, include_all_efforts=False):
        fake.calls.append(("get_activity", activity_id))
        raise error

    fake.get_activity = limited  # type: ignore[method-assign]
    with pytest.raises(strava.DetailsRateLimitedError):
        followups.fetch_details(str(_activity(10).id))
    assert queue.connection.ttl(followups.DETAILS_PAUSE_KEY) > 0
    with pytest.raises(followups.DetailsPausedError):  # without asking Strava
        followups.fetch_details(str(_activity(11).id))
    assert _details_calls(fake).count(11) == 0


async def test_other_failures_are_retried(linked, fake):
    def down(activity_id, include_all_efforts=False):
        raise exc.Fault("500 Server Error")

    fake.get_activity = down  # type: ignore[method-assign]
    with pytest.raises(strava.DetailsFailedError):
        followups.fetch_details(str(_activity(10).id))


async def test_the_api_queues_a_details_job(linked, fake, client):
    headers = await _api_headers(linked)
    activity = _activity(10)
    r = await linked.post(f"{API}/activities/{activity.id}/details-job", headers=headers)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["job_id"] == followups.details_job_id(activity.id) and not body["already_queued"]
    assert body["status"] == "finished"  # the test queue runs it at once
    assert _activity(10).calories_kcal == 640.0
    r = await linked.get(f"{API}/jobs/{body['job_id']}", headers=headers)
    assert r.status_code == 200 and r.json()["result"] == "fetched"  # the owner may poll it

    await signup(client, "other@example.com")
    other = _add(_user_id("other@example.com"), 99, None)  # someone else's
    r = await linked.post(f"{API}/activities/{other}/details-job", headers=headers)
    assert r.status_code == 404


async def test_a_pending_details_job_is_returned_not_doubled(linked, fake, async_queue):
    headers = await _api_headers(linked)
    url = f"{API}/activities/{_activity(10).id}/details-job"
    first = (await linked.post(url, headers=headers)).json()
    second = (await linked.post(url, headers=headers)).json()
    assert second == {**first, "already_queued": True}
    page = (await linked.get(f"/activities/{_activity(10).id}")).text
    assert "Queued to be fetched in the background, from " in page  # its start time


async def test_the_button_queues_a_job_when_strava_is_rate_limited(linked, fake, async_queue):
    def limited(activity_id, include_all_efforts=False):
        raise exc.RateLimitExceeded("Rate limit exceeded")

    fake.get_activity = limited  # type: ignore[method-assign]
    activity = _activity(10)
    url = f"/activities/{activity.id}"
    r = await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    assert r.headers["location"] == f"{url}?msg=details_queued"
    job = Job.fetch(followups.details_job_id(activity.id), connection=async_queue.connection)
    assert job.args == (str(activity.id), False, True)  # spaced: it took a start time


# --- Backfill --------------------------------------------------------------------------


async def test_backfill_takes_the_newest_without_details(linked, fake):
    headers = await _api_headers(linked)
    r = await linked.post(f"{API}/activities/details/backfill", headers=headers, json={"count": 2})
    assert r.status_code == 202, r.text
    assert _without_details() == {12, 13, 14}  # 10 and 11 were the newest without
    r = await linked.post(f"{API}/activities/details/backfill", headers=headers, json={"count": 2})
    assert _without_details() == {14}


async def test_backfill_leaves_unlinked_activities_alone(linked, fake, client):
    await signup(client, "other@example.com")
    _add(_user_id("other@example.com"), 500, datetime.now(UTC))  # not linked
    with sync_session() as s:
        found = strava.missing_details(s, None, limit=100)
    assert _activity(500).id not in {a for a, _ in found}
    assert len(found) == 5


@pytest.mark.parametrize("count", [0, 101])
async def test_backfill_counts_are_limited(linked, count):
    headers = await _api_headers(linked)
    r = await linked.post(
        f"{API}/activities/details/backfill", headers=headers, json={"count": count}
    )
    assert r.status_code == 422
    r = await linked.post("/settings/details/backfill", data={"count": count, "csrf": csrf(linked)})
    assert r.status_code == 422


def test_the_schemas_limit_is_the_jobs():
    [limit] = [m.le for m in DetailsBackfill.model_fields["count"].metadata if hasattr(m, "le")]
    assert limit == followups.BACKFILL_MAX


async def test_backfill_jobs_are_spaced_out_and_pending_ones_passed_over(linked, async_queue):
    uid = str(_user_id())
    assert followups.backfill_details(uid, 2) == {"queued": 2, "no_slot": 0}
    assert followups.backfill_details(uid, 2) == {"queued": 2, "no_slot": 0}  # the next two
    registry = ScheduledJobRegistry(queue=async_queue)
    times = sorted(
        registry.get_scheduled_time(followups.details_job_id(_activity(n).id))
        for n in (10, 11, 12, 13)
    )
    gaps = {(b - a).total_seconds() for a, b in itertools.pairwise(times)}
    assert gaps == {followups.DETAILS_SPACING_S}
    assert followups.details_job_id(_activity(14).id) not in registry.get_job_ids()


def test_slots_follow_on_from_earlier_backfills():
    redis = fakeredis.FakeRedis()
    gap = followups.DETAILS_SPACING_S
    assert followups.reserve_slots(redis, 3, now=1000.0) == [1000.0, 1020.0, 1040.0]
    assert followups.reserve_slots(redis, 2, now=1001.0) == [1000.0 + 3 * gap, 1000.0 + 4 * gap]
    assert followups.reserve_slots(redis, 1, now=5000.0) == [5000.0]  # long after: starts now


def test_slots_keep_to_the_daily_limit_and_the_horizon(monkeypatch):
    monkeypatch.setattr(get_settings(), "strava_details_per_day", 2)
    redis = fakeredis.FakeRedis()
    noon = datetime(2026, 12, 9, 12, tzinfo=UTC).timestamp()
    day = 86400.0
    midnight = datetime(2026, 12, 10, tzinfo=UTC).timestamp()
    gap = followups.DETAILS_SPACING_S
    slots = followups.reserve_slots(redis, 10, now=noon)
    # Two today, two tomorrow (from midnight UTC, when Strava's daily limit resets), and two
    # the day after: the horizon (two days from now) ends it there.
    assert slots == [
        noon,
        noon + gap,
        midnight,
        midnight + gap,
        midnight + day,
        midnight + day + gap,
    ]
    assert followups.reserve_slots(redis, 1, now=noon + 60) == []  # all booked
    # Two days on, that day's are booked too, so the next is the midnight after; a day later,
    # one is free at once.
    assert followups.reserve_slots(redis, 1, now=noon + 2 * day) == [midnight + 2 * day]
    assert followups.reserve_slots(redis, 1, now=noon + 4 * day) == [noon + 4 * day]


async def test_one_backfill_at_a_time(linked, async_queue):
    headers = await _api_headers(linked)
    url = f"{API}/activities/details/backfill"
    first = (await linked.post(url, headers=headers, json={"count": 10})).json()
    second = (await linked.post(url, headers=headers, json={"count": 10})).json()
    assert second == {**first, "already_queued": True}
    r = await linked.post("/settings/details/backfill", data={"count": 10, "csrf": csrf(linked)})
    assert r.headers["location"] == "/settings?msg=details_backfill_running#details"


async def test_settings_offers_a_backfill(linked):
    page = (await linked.get("/settings")).text
    assert 'id="details"' in page
    assert "<strong>5</strong> of yours have none yet, or have them from before" in page
    r = await linked.post("/settings/details/backfill", data={"count": 10, "csrf": csrf(linked)})
    assert r.headers["location"] == "/settings?msg=details_backfill_queued#details"
    page = (await linked.get("/settings")).text
    assert "All of yours have them." in page and 'action="/settings/details/backfill"' not in page


async def test_admins_backfill_for_everyone(linked, fake):
    headers = await _api_headers(linked)
    r = await linked.post(f"{API}/admin/details/backfill", headers=headers, json={"count": 3})
    assert r.status_code == 403
    r = await linked.post("/admin/details/backfill", data={"count": 3, "csrf": csrf(linked)})
    assert r.status_code == 403

    make_superuser()
    page = (await linked.get("/admin/jobs")).text
    assert 'action="/admin/details/backfill"' in page
    r = await linked.post("/admin/details/backfill", data={"count": 3, "csrf": csrf(linked)})
    assert r.headers["location"] == "/admin/jobs?msg=details_backfill_queued#details_backfill"
    assert _without_details() == {13, 14}
    headers = await _api_headers(linked)
    r = await linked.post(f"{API}/admin/details/backfill", headers=headers, json={"count": 3})
    assert r.status_code == 202
    assert _without_details() == set()


async def test_a_failed_backfill_is_retried_through_its_claim(linked, async_queue, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("database down")

    uid = str(_user_id())
    real = strava.missing_details
    monkeypatch.setattr(strava, "missing_details", broken)
    await linked.post(
        f"{API}/activities/details/backfill", headers=await _api_headers(linked), json={"count": 2}
    )
    SimpleWorker([async_queue], connection=async_queue.connection).work(burst=True)
    [failed] = async_queue.failed_job_registry.get_job_ids()
    assert Job.fetch(failed, connection=async_queue.connection).args == (uid, 2)

    monkeypatch.setattr(strava, "missing_details", real)
    assert job_service.retry_failed(async_queue, "details_backfill") == 1
    claim = async_queue.connection.get(followups.backfill_key(uid))
    assert claim is not None and claim.decode() != failed


async def test_backfill_looks_past_any_number_of_pending_ones(linked, async_queue, monkeypatch):
    monkeypatch.setattr(followups, "BACKFILL_PAGE", 2)
    uid = str(_user_id())
    # 10 to 13, still scheduled; then two pages of them are passed over.
    assert followups.backfill_details(uid, 4) == {"queued": 4, "no_slot": 0}
    assert followups.backfill_details(uid, 1) == {"queued": 1, "no_slot": 0}
    registry = ScheduledJobRegistry(queue=async_queue)
    assert followups.details_job_id(_activity(14).id) in registry.get_job_ids()
    assert followups.backfill_details(uid, 1) == {"queued": 0, "no_slot": 0}  # none left


async def test_backfills_stop_choosing_what_strava_no_longer_has(linked, fake):
    fake.missing.add(10)
    uid = str(_user_id())
    followups.backfill_details(uid, 1)
    assert _activity(10).details_gone_at is not None
    followups.backfill_details(uid, 1)
    assert _details_calls(fake).count(10) == 1  # not asked again
    assert _without_details() == {10, 12, 13, 14}  # 11 was next

    fake.missing.discard(10)  # back (made public again, say): fetching it clears the mark
    assert followups.fetch_details(str(_activity(10).id), False) == "fetched"
    assert _activity(10).details_gone_at is None


async def test_a_revoked_grant_ends_the_job_rather_than_retrying(linked, fake):
    def revoked(activity_id, include_all_efforts=False):
        raise exc.AccessUnauthorized("Unauthorized")

    fake.get_activity = revoked  # type: ignore[method-assign]
    activity = _activity(10)
    assert followups.fetch_details(str(activity.id)) == "revoked"
    url = f"/activities/{activity.id}"
    r = await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    assert r.headers["location"] == f"{url}?msg=strava_revoked"


async def test_retried_details_jobs_are_spaced_out(linked, fake, async_queue, monkeypatch):
    def down(activity_id, include_all_efforts=False):
        raise exc.Fault("500 Server Error")

    fake.get_activity = down  # type: ignore[method-assign]
    monkeypatch.setattr(followups, "DETAILS_RETRY", None)  # fail for good at once
    uid = _user_id()
    for n in (10, 11, 12):
        followups.queue_details(async_queue, _activity(n).id, uid)
    SimpleWorker([async_queue], connection=async_queue.connection).work(burst=True)
    assert async_queue.failed_job_registry.count == 3

    assert job_service.retry_failed(async_queue, "details") == 3
    assert async_queue.failed_job_registry.count == 0
    registry = ScheduledJobRegistry(queue=async_queue)
    ids = [followups.details_job_id(_activity(n).id) for n in (10, 11, 12)]
    times = sorted(registry.get_scheduled_time(i) for i in ids)
    gaps = {(b - a).total_seconds() for a, b in itertools.pairwise(times)}
    assert gaps == {followups.DETAILS_SPACING_S}
    job = Job.fetch(ids[0], connection=async_queue.connection)
    assert job.args == (str(_activity(10).id), True, True) and job.meta["user_id"] == str(uid)


async def test_the_api_says_when_background_details_are_booked(linked, monkeypatch):
    monkeypatch.setattr(followups, "reserve_slots", lambda *a, **k: [])
    r = await linked.post(
        f"{API}/activities/{_activity(10).id}/details-job", headers=await _api_headers(linked)
    )
    assert r.status_code == 429


async def test_a_rate_limited_button_pauses_details_jobs(linked, fake, async_queue):
    def limited(activity_id, include_all_efforts=False):
        raise exc.RateLimitExceeded("Rate limit exceeded")

    fake.get_activity = limited  # type: ignore[method-assign]
    url = f"/activities/{_activity(10).id}"
    await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    assert async_queue.connection.ttl(followups.DETAILS_PAUSE_KEY) > 0


async def test_deactivated_users_get_no_details(linked, fake, client):
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.is_active = False
        s.add(user)
        s.commit()
    with sync_session() as s:
        assert strava.missing_details(s, None, limit=100) == []
    assert followups.fetch_details(str(_activity(10).id)) == "inactive"
    fake.calls.clear()
    fake.activities.append(make_activity(2, days_ago=0))
    jobs.sync_strava_activities(str(_user_id()))
    assert _details_calls(fake) == []  # synced, but no details job
    assert _activity(2).details_fetched_at is None


def test_past_days_counts_are_dropped():
    redis = fakeredis.FakeRedis()
    noon = datetime(2026, 12, 9, 12, tzinfo=UTC).timestamp()
    followups.reserve_slots(redis, 1, now=noon)
    followups.reserve_slots(redis, 1, now=noon + 2 * 86400)
    assert redis.hkeys(followups.DETAILS_PER_DAY_KEY) == [b"2026-12-11"]


async def test_a_rate_limited_api_fetch_pauses_details_jobs(linked, fake, queue):
    def limited(activity_id, include_all_efforts=False):
        raise exc.RateLimitExceeded("Rate limit exceeded")

    fake.get_activity = limited  # type: ignore[method-assign]
    r = await linked.post(
        f"{API}/activities/{_activity(10).id}/fetch-details", headers=await _api_headers(linked)
    )
    assert r.status_code == 429
    assert queue.connection.ttl(followups.DETAILS_PAUSE_KEY) > 0


async def test_retrying_says_when_some_details_jobs_stay_failed(
    linked, fake, async_queue, monkeypatch
):
    def down(activity_id, include_all_efforts=False):
        raise exc.Fault("500 Server Error")

    fake.get_activity = down  # type: ignore[method-assign]
    monkeypatch.setattr(followups, "DETAILS_RETRY", None)
    uid = _user_id()
    for n in (10, 11):
        followups.queue_details(async_queue, _activity(n).id, uid)
    SimpleWorker([async_queue], connection=async_queue.connection).work(burst=True)
    make_superuser()
    real = followups.reserve_slots
    monkeypatch.setattr(followups, "reserve_slots", lambda redis, count, **k: real(redis, 1, **k))
    r = await linked.post("/admin/jobs/retry", data={"kind": "details", "csrf": csrf(linked)})
    assert r.headers["location"] == "/admin/jobs?msg=details_retried_some#details"
    assert async_queue.failed_job_registry.count == 1
    monkeypatch.setattr(followups, "reserve_slots", lambda redis, count, **k: [])
    r = await linked.post("/admin/jobs/retry", data={"kind": "details", "csrf": csrf(linked)})
    assert r.headers["location"] == "/admin/jobs?msg=details_retried_none#details"
    assert async_queue.failed_job_registry.count == 1  # still there, not dropped


def test_strava_clients_never_sleep_on_rate_limits(monkeypatch):
    from stravalib.util import limiter

    def no_sleep(seconds):
        raise AssertionError(f"slept {seconds}s")

    monkeypatch.setattr(limiter.time, "sleep", no_sleep)
    client = strava.new_client("token")
    # As Strava sends them: overall limits with room left, the read limits used up (what a
    # GET is judged by). stravalib's own limiter would sleep here until the UTC day is over.
    headers = {
        "X-RateLimit-Limit": "200,2000",
        "X-RateLimit-Usage": "120,1500",
        "X-ReadRateLimit-Limit": "100,1000",
        "X-ReadRateLimit-Usage": "100,1000",
    }
    client.protocol.rate_limiter(headers, "GET")  # returns, doesn't wait


async def test_a_slot_whose_job_wasnt_queued_is_given_back(linked, async_queue, monkeypatch):
    monkeypatch.setattr(get_settings(), "strava_details_per_day", 1)
    activity = _activity(10)
    real = followups.queue_details
    calls = []

    def appeared_meanwhile(queue, activity_id, user_id, **kwargs):
        # Another request queued one between the check and here.
        calls.append(activity_id)
        real(queue, activity_id, user_id)
        return False

    monkeypatch.setattr(followups, "queue_details", appeared_meanwhile)
    followups.request_details(async_queue, activity.id, _user_id())
    assert calls == [activity.id]
    monkeypatch.setattr(followups, "queue_details", real)
    # The day's only start time was given back, so this one gets it.
    assert followups.reserve_slots(async_queue.connection, 1)


async def test_retrying_keeps_the_failure_until_its_job_is_queued(
    linked, fake, async_queue, monkeypatch
):
    def down(activity_id, include_all_efforts=False):
        raise exc.Fault("500 Server Error")

    fake.get_activity = down  # type: ignore[method-assign]
    monkeypatch.setattr(followups, "DETAILS_RETRY", None)
    followups.queue_details(async_queue, _activity(10).id, _user_id())
    SimpleWorker([async_queue], connection=async_queue.connection).work(burst=True)
    [failed] = async_queue.failed_job_registry.get_job_ids()
    assert job_service.retry_failed(async_queue, "details") == 1
    # Queueing the new job (same id) took the failed one off the failed list.
    assert async_queue.failed_job_registry.get_job_ids() == []
    assert Job.fetch(failed, connection=async_queue.connection).get_status() == "scheduled"


# --- Metrics -----------------------------------------------------------------------------


async def test_details_jobs_count_what_happened(linked, fake, queue):
    from app.core import counters
    from tests.test_counters import count

    redis = queue.connection
    before = count(redis, counters.DETAILS_FETCHES, result="fetched")
    old = _activity(10).id
    followups.fetch_details(str(old))
    followups.fetch_details(str(old))

    def limited(activity_id, include_all_efforts=False):
        raise exc.RateLimitExceeded("Rate limit exceeded")

    fake.get_activity = limited  # type: ignore[method-assign]
    with pytest.raises(strava.DetailsRateLimitedError):
        followups.fetch_details(str(_activity(11).id))
    with pytest.raises(followups.DetailsPausedError):
        followups.fetch_details(str(_activity(12).id))
    redis.delete(followups.DETAILS_PAUSE_KEY)

    def down(activity_id, include_all_efforts=False):
        raise exc.Fault("500 Server Error")

    fake.get_activity = down  # type: ignore[method-assign]
    with pytest.raises(strava.DetailsFailedError):
        followups.fetch_details(str(_activity(13).id))

    def n(result: str) -> int:
        return count(redis, counters.DETAILS_FETCHES, result=result)

    assert n("fetched") == before + 1
    assert (n("had_details"), n("rate_limited"), n("paused"), n("error")) == (1, 1, 1, 1)


async def test_backfills_count_what_they_queued(linked, fake, queue):
    from app.core import counters
    from tests.test_counters import count

    headers = await _api_headers(linked)
    r = await linked.post(f"{API}/activities/details/backfill", headers=headers, json={"count": 2})
    assert r.status_code == 202, r.text
    assert count(queue.connection, counters.DETAILS_QUEUED, by="backfill") == 2
    assert count(queue.connection, counters.DETAILS_QUEUED, by="trickle") == 0
    assert count(queue.connection, counters.DETAILS_NO_SLOT, by="backfill") == 0


async def test_refusals_are_counted_even_if_queueing_then_fails(linked, queue, monkeypatch):
    from app.core import counters
    from tests.test_counters import count

    real = followups.reserve_slots
    monkeypatch.setattr(followups, "reserve_slots", lambda redis, n, **k: real(redis, 1, **k))

    def fails(*args, **kwargs):
        raise ConnectionError("redis blinked")

    monkeypatch.setattr(followups, "queue_details", fails)
    with pytest.raises(ConnectionError):
        followups.backfill_details(None, 3)
    assert count(queue.connection, counters.DETAILS_NO_SLOT, by="backfill") == 2
    assert count(queue.connection, counters.DETAILS_QUEUED, by="backfill") == 0


async def test_activity_counts_for_the_activities_gauge(linked, fake):
    from app.core.db import get_async_session
    from app.services.activities import activity_counts

    async for session in get_async_session():
        # Six stored; the recent one got its full details when it was first synced.
        assert await activity_counts(session) == {"stored": 6, "missing_details": 5, "unlisted": 0}
    followups.fetch_details(str(_activity(10).id))
    with sync_session() as s:  # outdated details count as missing again
        row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 1)).one()
        row.details_version = 0
        s.add(row)
        s.commit()
    async for session in get_async_session():
        assert await activity_counts(session) == {"stored": 6, "missing_details": 5, "unlisted": 0}


# --- Strava's own count of the day's reads -----------------------------------------------


def _strava_reads(redis, used: int, limit: int = 1000) -> None:
    """Strava's last answer said this much of its daily read limit is used (as the response
    hook stores it), just now."""
    from app.core import time as server_time
    from app.services import strava_metrics

    at = int(server_time.now().timestamp())
    redis.hset(
        strava_metrics.RATE_LIMIT_KEY,
        mapping={"read_daily_limit": limit, "read_daily_used": used, "read_at": at},
    )


def test_stravas_reads_are_low_within_the_margin(monkeypatch, clock):
    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))
    redis = fakeredis.FakeRedis()
    assert not followups.strava_reads_low(redis)  # Strava hasn't answered: our own count rules
    for used, low in ((849, False), (850, True), (1000, True)):
        _strava_reads(redis, used)  # the default margin, 150, keeps the last 150 of 1,000
        assert followups.strava_reads_low(redis) is low
    monkeypatch.setattr(get_settings(), "strava_details_read_margin", 0)
    _strava_reads(redis, 999)
    assert not followups.strava_reads_low(redis)
    _strava_reads(redis, 1000)
    yesterday = datetime(2026, 12, 8, 23, tzinfo=UTC).timestamp()  # answered then: reset since
    redis.hset("strava:rate-limit", "read_at", int(yesterday))
    assert not followups.strava_reads_low(redis)


async def test_spaced_jobs_wait_for_midnight_when_stravas_reads_run_low(
    linked, fake, async_queue, clock
):
    from tests.test_counters import count

    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))

    redis = async_queue.connection
    _strava_reads(redis, 900)
    uid = _user_id()
    activity = _activity(10)
    fake.calls.clear()
    # A job that took a start time (a backfill's): it doesn't ask Strava, and moves to the
    # other id, after midnight UTC, still spaced and counted.
    assert followups.fetch_details(str(activity.id), True, True) == "deferred"
    assert _details_calls(fake) == []
    assert count(redis, counters.DETAILS_FETCHES, result="deferred") == 1
    usual, later = followups.details_job_ids(activity.id)
    registry = ScheduledJobRegistry(queue=async_queue)
    at = registry.get_scheduled_time(later)
    assert at >= followups.next_midnight() and at.astimezone(UTC).hour == 0
    assert Job.fetch(later, connection=redis).args == (str(activity.id), True, True)
    tomorrow = followups._day(followups.next_midnight().timestamp())
    assert int(redis.hget(followups.DETAILS_PER_DAY_KEY, tomorrow)) == 1

    # Pending under its other id: nothing queues a second job for it.
    assert followups.details_pending(async_queue, activity.id) is not None
    assert not followups.queue_details(async_queue, activity.id, uid)
    enqueued = followups.request_details(async_queue, activity.id, uid)
    assert (enqueued.job_id, enqueued.created) == (later, False)
    assert followups.backfill_details(str(uid), 1) == {"queued": 1, "no_slot": 0}
    assert usual not in registry.get_job_ids()  # the backfill took the next one, 11
    assert followups.details_job_id(_activity(11).id) in registry.get_job_ids()

    # New activities' details (no start time) and the button aren't held back.
    assert followups.fetch_details(str(activity.id), True) == "fetched"
    assert _details_calls(fake) == [10]


async def test_a_deferred_job_takes_turns_between_its_two_ids(linked, fake, async_queue, clock):
    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))
    fake.calls.clear()
    redis = async_queue.connection
    _strava_reads(redis, 990)
    activity = _activity(10)
    usual, later = followups.details_job_ids(activity.id)
    from app.worker.queue import enqueue_unless_active

    # Running as its other id (a deferred one, now due), it moves back to the usual one.
    enqueue_unless_active(
        async_queue,
        later,
        followups.fetch_details,
        str(activity.id),
        True,
        True,
        user_id=_user_id(),
    )
    SimpleWorker([async_queue], connection=redis).work(burst=True)
    assert Job.fetch(later, connection=redis).return_value() == "deferred"
    job = Job.fetch(usual, connection=redis)
    assert job.get_status() == "scheduled" and job.meta["user_id"] == str(_user_id())
    assert _details_calls(fake) == []


async def test_a_deferred_job_with_no_start_free_tries_again_later(
    linked, fake, async_queue, monkeypatch
):
    fake.calls.clear()
    _strava_reads(async_queue.connection, 990)
    monkeypatch.setattr(followups, "reserve_slots", lambda *a, **k: [])
    with pytest.raises(followups.DetailsPausedError):
        followups.fetch_details(str(_activity(10).id), True, True)
    assert _details_calls(fake) == []


def test_the_trickle_leaves_the_rest_of_its_day(monkeypatch):
    monkeypatch.setattr(get_settings(), "strava_details_per_day", 4)
    monkeypatch.setattr(get_settings(), "strava_details_trickle_percent", 50)
    assert followups.trickle_per_day() == 2
    redis = fakeredis.FakeRedis()
    noon = datetime(2026, 12, 9, 12, tzinfo=UTC).timestamp()
    midnight = datetime(2026, 12, 10, tzinfo=UTC).timestamp()
    gap = followups.DETAILS_SPACING_S
    # The trickle's share of today, and nothing of later days (they'd put people behind it).
    slots = followups.reserve_slots(redis, 10, now=noon, per_day=2, today_only=True)
    assert slots == [noon, noon + gap]
    assert followups.reserve_slots(redis, 1, now=noon, per_day=2, today_only=True) == []
    # People's own get the rest of today, straight after it.
    assert followups.reserve_slots(redis, 3, now=noon) == [noon + 2 * gap, noon + 3 * gap, midnight]
    monkeypatch.setattr(get_settings(), "strava_details_trickle_percent", 0)
    assert followups.trickle_per_day() == 0
    assert followups.reserve_slots(redis, 1, now=noon, per_day=0, today_only=True) == []


async def test_its_two_ids_cant_both_be_queued_at_once(linked, async_queue, monkeypatch):
    """A retry under one id and a backfill under the other, at the same moment: the second
    waits for the first's lock (here, gives up at once), so only one is queued."""
    from redis.exceptions import LockError

    monkeypatch.setattr(followups, "LOCK_WAIT_S", 0.05)
    activity, uid = _activity(10), _user_id()
    usual, later = followups.details_job_ids(activity.id)
    real = followups.active_ids
    raced: list[object] = []

    def racing(queue, ids):
        found = real(queue, ids)  # checked: none pending yet
        if not raced:  # and before it queues, the other id is queued
            try:
                raced.append(followups.queue_details(async_queue, activity.id, uid, job_id=later))
            except LockError:
                raced.append("locked out")
        return found

    monkeypatch.setattr(followups, "active_ids", racing)
    assert followups.queue_details(async_queue, activity.id, uid)
    assert raced == ["locked out"]
    assert real(async_queue, [usual, later]) == {usual}
