"""The nightly full details trickle: a server setting (activities a night, 0 = off), started
once a day after 3am by worker maintenance, taking users in turn. Strava is FakeStrava."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import fakeredis
import pytest
from rq import Queue
from rq.registry import ScheduledJobRegistry
from sqlmodel import col, select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaActivity
from app.services import strava
from app.worker import followups
from app.worker.queue import get_queue
from app.worker.worker import TerminatorWorker
from tests.fakes import FakeStrava, make_activity
from tests.test_activities import _user_id
from tests.test_web import _api_headers, csrf, link_strava, make_superuser, signup

API = "/api/v1/admin/details-trickle"
NY = ZoneInfo("America/New_York")


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    # Older than FOLLOWUP_MAX_AGE_DAYS: no details follow-ups, so only the trickle fetches.
    f = FakeStrava(activities=[make_activity(10 + i, days_ago=10 + i) for i in range(5)])
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def admin(client, fake):
    await signup(client)
    await link_strava(client)
    make_superuser()
    return client


@pytest.fixture
def async_queue(app, queue) -> Queue:
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    return q


async def _set(client, per_night: int) -> None:
    r = await client.patch(API, headers=await _api_headers(client), json={"per_night": per_night})
    assert r.status_code == 200, r.text


def _without_details() -> set[int]:
    with sync_session() as s:
        missing = col(StravaActivity.details_fetched_at).is_(None)
        return {a.strava_id for a in s.exec(select(StravaActivity).where(missing))}


# --- The setting -----------------------------------------------------------------------


async def test_admins_set_it_and_its_off_by_default(admin):
    headers = await _api_headers(admin)
    assert (await admin.get(API, headers=headers)).json() == {"per_night": 0}
    await _set(admin, 50)
    assert (await admin.get(API, headers=headers)).json() == {"per_night": 50}
    for bad in (-1, followups.TRICKLE_MAX + 1):
        r = await admin.patch(API, headers=headers, json={"per_night": bad})
        assert r.status_code == 422

    page = (await admin.get("/admin")).text
    assert 'id="details-trickle"' in page and 'name="per_night"' in page and 'value="50"' in page
    assert "the trickle takes at most 201 of those" in page  # 67% of 300: the rest is people's
    r = await admin.post("/admin/details-trickle", data={"per_night": 0, "csrf": csrf(admin)})
    assert r.headers["location"] == "/admin?msg=trickle_saved#details-trickle"
    assert (await admin.get(API, headers=headers)).json() == {"per_night": 0}


async def test_only_superusers(client, fake):
    await signup(client)
    headers = await _api_headers(client)
    assert (await client.get(API, headers=headers)).status_code == 403
    r = await client.patch(API, headers=headers, json={"per_night": 5})
    assert r.status_code == 403
    r = await client.post("/admin/details-trickle", data={"per_night": 5, "csrf": csrf(client)})
    assert r.status_code == 403


# --- Starting it -----------------------------------------------------------------------


async def test_it_starts_once_a_night_after_3am_server_time(admin, async_queue, monkeypatch):
    monkeypatch.setattr(get_settings(), "timezone", NY)
    before = datetime(2026, 12, 9, 7, 30, tzinfo=UTC)  # 02:30 in New York
    after = datetime(2026, 12, 9, 8, 30, tzinfo=UTC)  # 03:30
    assert not followups.maybe_start_trickle(async_queue, after)  # off
    await _set(admin, 3)
    assert not followups.maybe_start_trickle(async_queue, before)
    assert followups.maybe_start_trickle(async_queue, after)
    assert not followups.maybe_start_trickle(async_queue, after.replace(hour=20))  # done today
    [job] = async_queue.get_jobs()
    assert job.func_name == "app.worker.followups.trickle_details"
    assert job.retries_left == followups.RETRY.max  # a failed night is tried again
    assert tuple(job.args) == ("2026-12-09",)  # its night, which its tally is kept by
    assert followups.maybe_start_trickle(async_queue, after.replace(day=10))  # the next night


async def test_if_queueing_fails_the_next_run_tries_again(admin, async_queue, monkeypatch):
    await _set(admin, 3)
    monkeypatch.setattr(get_settings(), "timezone", NY)
    at = datetime(2026, 12, 9, 8, 30, tzinfo=UTC)  # 03:30 in New York
    real = followups.enqueue

    def broken(*args, **kwargs):
        raise ConnectionError("redis went away")

    monkeypatch.setattr(followups, "enqueue", broken)
    with pytest.raises(ConnectionError):
        followups.maybe_start_trickle(async_queue, at)
    assert not async_queue.connection.exists(followups.trickle_key("2026-12-09"))
    monkeypatch.setattr(followups, "enqueue", real)
    assert followups.maybe_start_trickle(async_queue, at)


async def test_worker_maintenance_starts_it(admin, async_queue, monkeypatch):
    await _set(admin, 3)
    monkeypatch.setattr(get_settings(), "timezone", NY)
    monkeypatch.setattr(
        "app.core.time.now", lambda: datetime(2026, 12, 9, 4, tzinfo=NY)
    )  # 4am there
    TerminatorWorker([async_queue], connection=async_queue.connection).run_maintenance_tasks()
    assert [j.func_name for j in async_queue.get_jobs()] == ["app.worker.followups.trickle_details"]


async def test_a_failing_trickle_doesnt_stop_maintenance(async_queue, monkeypatch):
    def broken(queue, now=None):
        raise RuntimeError("database down")

    monkeypatch.setattr(followups, "maybe_start_trickle", broken)
    TerminatorWorker([async_queue], connection=async_queue.connection).run_maintenance_tasks()


# --- What it fetches -------------------------------------------------------------------


async def test_it_fetches_the_nights_number_newest_first(admin, fake):
    await _set(admin, 2)
    assert followups.trickle_details("2026-12-09") == {"queued": 2, "no_slot": 0}
    assert _without_details() == {12, 13, 14}


async def test_a_retry_or_second_run_stays_within_the_nights_number(admin, fake, monkeypatch):
    """A retry after a failure partway queues only what's left of the night's number, and
    running it again once that's done queues nothing; the next night starts afresh."""
    await _set(admin, 3)
    real = followups.queue_details
    calls = 0

    def fails_on_the_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ConnectionError("redis blinked")
        return real(*args, **kwargs)

    monkeypatch.setattr(followups, "queue_details", fails_on_the_second)
    redis = followups.get_queue().connection
    with pytest.raises(ConnectionError):
        followups.trickle_details("2026-12-09")
    # The start times after the failure went back; the queued job's stays charged, and so does
    # the failed one's (its job may have been stored before the error). Both count towards
    # the night's number too.
    assert sum(int(n) for n in redis.hvals(followups.DETAILS_PER_DAY_KEY)) == 2
    assert int(redis.get(followups.trickle_tally_key("2026-12-09"))) == 2
    assert _without_details() == {11, 12, 13, 14}  # one queued (and, inline, run) first
    monkeypatch.setattr(followups, "queue_details", real)
    assert followups.trickle_details("2026-12-09") == {"queued": 1, "no_slot": 0}  # the retry
    assert len(_without_details()) == 3
    assert followups.trickle_details("2026-12-09") == {"queued": 0, "no_slot": 0}
    assert len(_without_details()) == 3
    assert followups.trickle_details("2026-12-10") == {"queued": 3, "no_slot": 0}


async def test_a_failure_before_queueing_gives_the_whole_claim_back(admin, fake, monkeypatch):
    """Failing while choosing activities or reserving start times can't have stored a job, so
    none of the night's number stays claimed: a retry queues all of it."""
    await _set(admin, 3)
    real = followups.reserve_slots

    def down(*args, **kwargs):
        raise ConnectionError("redis blinked")

    monkeypatch.setattr(followups, "reserve_slots", down)
    redis = followups.get_queue().connection
    for _ in range(2):  # repeated early failures don't use the night up either
        with pytest.raises(ConnectionError):
            followups.trickle_details("2026-12-09")
        assert int(redis.get(followups.trickle_tally_key("2026-12-09"))) == 0
    monkeypatch.setattr(followups, "reserve_slots", real)
    assert followups.trickle_details("2026-12-09") == {"queued": 3, "no_slot": 0}


async def test_a_job_queued_without_its_night_still_runs(admin, fake, monkeypatch):
    """Jobs queued before trickle_details took `day` call it with no arguments: today's
    night (in the server's TIMEZONE) is used, and counted like any other run."""
    await _set(admin, 2)
    monkeypatch.setattr(get_settings(), "timezone", NY)
    monkeypatch.setattr("app.core.time.now", lambda: datetime(2026, 12, 9, 8, 30, tzinfo=UTC))
    assert followups.trickle_details() == {"queued": 2, "no_slot": 0}
    redis = followups.get_queue().connection
    assert int(redis.get(followups.trickle_tally_key("2026-12-09"))) == 2


async def test_overlapping_runs_share_the_nights_number(admin, fake):
    """Each run claims its share before queueing (one atomic INCRBY), so a run that overlaps
    another (say 2 of 3 claimed and still being queued) gets only what's left; and a claim
    a killed worker never gave back means that night queues fewer, never more."""
    await _set(admin, 3)
    redis = followups.get_queue().connection
    redis.set(followups.trickle_tally_key("2026-12-09"), 2)  # another run is queueing 2
    assert followups.trickle_details("2026-12-09") == {"queued": 1, "no_slot": 0}
    assert _without_details() == {11, 12, 13, 14}
    assert int(redis.get(followups.trickle_tally_key("2026-12-09"))) == 3

    redis.set(followups.trickle_tally_key("2026-12-10"), 3)  # a run killed before giving back
    assert followups.trickle_details("2026-12-10") == {"queued": 0, "no_slot": 0}
    assert int(redis.get(followups.trickle_tally_key("2026-12-10"))) == 3


async def test_turned_off_before_it_runs_it_does_nothing(admin, fake):
    await _set(admin, 0)
    assert followups.trickle_details("2026-12-09") == {"queued": 0, "no_slot": 0}
    assert _without_details() == {10, 11, 12, 13, 14}


async def test_users_take_turns(admin, fake, client):
    # A second user, with another athlete and fewer activities.
    fake.athlete_id = 999
    fake.activities = [make_activity(20, days_ago=20), make_activity(21, days_ago=21)]
    await signup(client, "other@example.com")
    await link_strava(client)
    first, second = _user_id(), _user_id("other@example.com")
    by_id = {}
    with sync_session() as s:
        for a in s.exec(select(StravaActivity)):
            by_id[a.id] = (a.strava_id, a.user_id)
        picked = strava.missing_details(s, None, limit=100, in_turn=True)
    order = [by_id[a][0] for a, _ in picked]
    # Each user's newest, then each one's next, ...; the newest of a turn first.
    assert order == [10, 20, 11, 21, 12, 13, 14]
    assert {by_id[a][1] for a, _ in picked[:2]} == {first, second}


async def test_the_trickle_counts_its_start_and_what_it_queued(admin, fake, monkeypatch):
    from app.core import counters
    from tests.test_counters import count

    await _set(admin, 2)
    redis = followups.get_queue().connection
    monkeypatch.setattr(get_settings(), "timezone", NY)
    now = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)  # 4am in New York
    assert followups.maybe_start_trickle(followups.get_queue(), now)
    assert count(redis, counters.TRICKLE_STARTED) == 1
    assert count(redis, counters.DETAILS_QUEUED, by="trickle") == 2
    assert count(redis, counters.DETAILS_QUEUED, by="backfill") == 0


async def test_it_keeps_to_its_share_and_people_get_the_rest(
    admin, fake, async_queue, monkeypatch, clock
):
    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))
    monkeypatch.setattr(get_settings(), "strava_details_per_day", 4)
    monkeypatch.setattr(get_settings(), "strava_details_trickle_percent", 50)
    await _set(admin, 5)
    # A night above its share counts as the share: two, and none counted as finding no start
    # time (that's for real contention, and an alert).
    assert followups.trickle_details("2026-12-09") == {"queued": 2, "no_slot": 0}
    assert followups.trickle_details("2026-12-09") == {"queued": 0, "no_slot": 0}  # claimed
    # A person's backfill still gets today's other two, straight after it.
    assert followups.backfill_details(str(_user_id()), 3) == {"queued": 3, "no_slot": 0}
    registry = ScheduledJobRegistry(queue=async_queue)
    times = [registry.get_scheduled_time(i) for i in registry.get_job_ids()]
    midnight = datetime(2026, 12, 10, tzinfo=UTC)
    assert sorted(t < midnight for t in times) == [False, True, True, True, True]


async def test_it_books_nothing_past_its_utc_day(admin, fake, async_queue, monkeypatch, clock):
    clock(datetime(2026, 12, 9, 23, 59, 30, tzinfo=UTC))  # room for two before midnight UTC
    monkeypatch.setattr(get_settings(), "strava_details_per_day", 6)
    monkeypatch.setattr(get_settings(), "strava_details_trickle_percent", 50)
    await _set(admin, 3)
    # Tomorrow's start times would put people's own backfills behind it: the third waits for
    # the next night.
    assert followups.trickle_details("2026-12-09") == {"queued": 2, "no_slot": 1}
    registry = ScheduledJobRegistry(queue=async_queue)
    times = [registry.get_scheduled_time(i) for i in registry.get_job_ids()]
    assert len(times) == 2 and all(t < datetime(2026, 12, 10, tzinfo=UTC) for t in times)
