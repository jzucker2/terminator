"""Strava's API Policy without the webhook: syncs mark what Strava no longer lists, and a
check job deletes what Strava confirms is gone (deleted there, within 48 hours), a sync that
finds our access revoked unlinks and deletes what came from Strava, and while the webhook is
off a nightly full sync of every account makes sure both happen. Strava is FakeStrava."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import fakeredis
import pytest
from rq import Queue
from sqlmodel import select
from stravalib import exc

from app.core import counters
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaAccount, StravaActivity
from app.services import strava
from app.worker import jobs
from app.worker.queue import get_queue
from app.worker.worker import TerminatorWorker
from tests.fakes import FakeStrava, make_activity
from tests.test_counters import count
from tests.test_strava import _link

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def policy_on(monkeypatch) -> None:
    """Both are off by default; these tests are about what they do when on."""
    monkeypatch.setattr(get_settings(), "strava_forget_unlisted", True)
    monkeypatch.setattr(get_settings(), "strava_unlink_if_revoked", True)


def test_deleting_and_unlinking_are_off_by_default():
    fields = type(get_settings()).model_fields
    assert fields["strava_forget_unlisted"].default is False
    assert fields["strava_unlink_if_revoked"].default is False


@pytest.fixture
def async_queue(app, queue) -> Queue:
    """Replaces the inline test queue, so queued jobs wait to be looked at."""
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    return q


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    # 1 and 2 are recent (within an incremental sync's window); 30 is a month old.
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=1),
            make_activity(2, days_ago=2),
            make_activity(30, days_ago=30),
        ]
    )
    monkeypatch.setattr(strava, "new_client", f)
    return f


def _stored() -> set[int]:
    with sync_session() as s:
        return set(s.exec(select(StravaActivity.strava_id)))


def _user_id() -> str:
    with sync_session() as s:
        return str(s.exec(select(StravaAccount)).one().user_id)


def _drop(fake: FakeStrava, *ids: int) -> None:
    """Delete these on "Strava": it stops listing them, and they're not found."""
    fake.activities = [a for a in fake.activities if a["id"] not in ids]
    fake.missing.update(ids)


# --- Deleted on Strava ---------------------------------------------------------------------


async def _link_and_sync(client, auth_headers, fake: FakeStrava) -> None:
    """Link, then sync (with async_queue, linking's sync only waits in the queue)."""
    await _link(client, auth_headers, fake)
    jobs.sync_strava_activities(_user_id(), full=True)
    assert _stored() == {a["id"] for a in fake.activities}


def _marked() -> set[int]:
    with sync_session() as s:
        return set(
            s.exec(
                select(StravaActivity.strava_id).where(StravaActivity.unlisted_at.is_not(None))  # type: ignore[union-attr]
            )
        )


def _failing_on(fake: FakeStrava, error: Exception, *ids: int) -> list[int]:
    """Make get_activity raise `error` for these ids; returns the ids asked about, in order."""
    real = fake.get_activity
    asked: list[int] = []

    def failing(activity_id, include_all_efforts=False):
        asked.append(activity_id)
        if activity_id in ids:
            raise error
        return real(activity_id, include_all_efforts)

    fake.get_activity = failing
    return asked


def _rate_limited() -> exc.Fault:
    limited = exc.Fault("429 Too Many Requests")
    limited.response = SimpleNamespace(status_code=429)  # type: ignore[attr-defined]
    return limited


async def test_a_full_sync_marks_and_a_check_deletes_what_strava_no_longer_lists(
    client, auth_headers, fake, queue
):
    await _link(client, auth_headers, fake)
    assert _stored() == {1, 2, 30}
    _drop(fake, 2, 30)
    result = jobs.sync_strava_activities(_user_id(), full=True)
    assert result["unlisted"] == 2
    # The inline test queue ran the check the sync queued.
    assert _stored() == {1}
    assert _marked() == set()
    assert count(queue.connection, counters.ACTIVITIES_REMOVED, by="sync") == 2


async def test_the_sync_queues_one_check_per_user(client, auth_headers, fake, async_queue):
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2, 30)
    jobs.sync_strava_activities(_user_id(), full=True)
    jobs.sync_strava_activities(_user_id(), full=True)
    checks = [j for j in async_queue.get_jobs() if j.func == jobs.check_unlisted_activities]
    assert len(checks) == 1  # the second sync left it to the one queued
    assert checks[0].meta["user_id"] == _user_id()
    assert _stored() == {1, 2, 30}  # nothing deleted by the syncs themselves
    assert _marked() == {2, 30}
    assert not any(c[0] == "get_activity" for c in fake.calls)  # nor asked Strava


async def test_a_sync_that_cant_queue_its_check_still_succeeds(
    client, auth_headers, fake, async_queue, monkeypatch
):
    """Its work is stored, marks included: the next sync queues the check."""
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)

    def redis_down(*args, **kwargs):
        raise ConnectionError("Redis is down")

    real = jobs.queue_unlisted_check
    monkeypatch.setattr(jobs, "queue_unlisted_check", redis_down)
    assert jobs.sync_strava_activities(_user_id(), full=True)["unlisted"] == 1
    assert _marked() == {2}
    monkeypatch.setattr(jobs, "queue_unlisted_check", real)
    jobs.sync_strava_activities(_user_id(), full=True)
    assert any(j.func == jobs.check_unlisted_activities for j in async_queue.get_jobs())


async def test_the_unlisted_gauge_counts_what_waits_for_a_check(
    client, auth_headers, fake, async_queue
):
    from app.core.db import get_async_session
    from app.services.activities import activity_counts

    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2, 30)
    jobs.sync_strava_activities(_user_id(), full=True)
    async for session in get_async_session():
        assert (await activity_counts(session))["unlisted"] == 2
    jobs.check_unlisted_activities(_user_id())
    async for session in get_async_session():
        assert (await activity_counts(session))["unlisted"] == 0


async def test_the_unlisted_gauge_is_0_while_forgetting_is_off(
    client, auth_headers, fake, async_queue, monkeypatch
):
    """Marks left from when it was on aren't waiting for anything, so they don't alert."""
    from app.core.db import get_async_session
    from app.services.activities import activity_counts

    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)
    jobs.sync_strava_activities(_user_id(), full=True)
    monkeypatch.setattr(get_settings(), "strava_forget_unlisted", False)
    async for session in get_async_session():
        assert (await activity_counts(session))["unlisted"] == 0
    assert _marked() == {2}


async def test_a_check_keeps_one_strava_skipped_while_paging(client, auth_headers, fake, queue):
    """Strava's list missed one it still has (its pages shifted while the sync paged through,
    after a deletion): asked about, it's kept, and no longer marked."""
    await _link(client, auth_headers, fake)
    skipped = next(a for a in fake.activities if a["id"] == 30)
    fake.activities = [a for a in fake.activities if a["id"] != 30]  # not listed, not missing
    assert jobs.sync_strava_activities(_user_id(), full=True)["unlisted"] == 1
    assert _stored() == {1, 2, 30}
    assert _marked() == set()
    assert ("get_activity", 30) in fake.calls
    fake.activities.append(skipped)


async def test_a_check_saves_in_batches(client, auth_headers, fake, async_queue, monkeypatch):
    monkeypatch.setattr(strava, "CHECK_BATCH", 1)
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2, 30)
    jobs.sync_strava_activities(_user_id(), full=True)
    assert jobs.check_unlisted_activities(_user_id()) == {"removed": 2, "kept": 0, "left": 0}
    assert _stored() == {1}


async def test_a_rate_limited_check_saves_what_it_learned_and_fails(
    client, auth_headers, fake, async_queue
):
    """It fails (so RQ retries it) after storing what it learned; the retry asks about what's
    still marked, and the sync isn't affected."""
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2, 30)
    real = fake.get_activity
    asked = _failing_on(fake, _rate_limited(), 2)
    result = jobs.sync_strava_activities(_user_id(), full=True)  # queued the check
    assert "unlisted" in result
    assert count(async_queue.connection, counters.STRAVA_SYNCS, kind="full", result="error") == 0
    with pytest.raises(exc.Fault):
        jobs.check_unlisted_activities(_user_id())
    assert asked == [30, 2]  # oldest first, and stopped at the rate limit
    assert _stored() == {1, 2}  # 30 went; 2 waits for the retry
    assert _marked() == {2}
    assert count(async_queue.connection, counters.ACTIVITIES_REMOVED, by="sync") == 1
    fake.get_activity = real
    assert jobs.check_unlisted_activities(_user_id())["removed"] == 1  # the retry
    assert _stored() == {1}


async def test_an_error_on_one_skips_it_and_the_check_carries_on(
    client, auth_headers, fake, async_queue
):
    """One Strava fails on stays marked, without stopping the rest; then the check fails, so
    its retry asks about that one again."""
    fake.activities.append(make_activity(40, days_ago=40))
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 30, 40)
    fake.missing.discard(40)
    real = fake.get_activity
    asked = _failing_on(fake, exc.Fault("500 Server Error"), 40)
    jobs.sync_strava_activities(_user_id(), full=True)
    with pytest.raises(strava.UnlistedCheckIncompleteError):  # so RQ retries it soon
        jobs.check_unlisted_activities(_user_id())
    assert asked == [40, 30]  # carried on past 40
    assert _stored() == {1, 2, 40}
    assert _marked() == {40}
    assert count(async_queue.connection, counters.ACTIVITIES_REMOVED, by="sync") == 1
    fake.get_activity = real  # Strava recovered: the retry asks about 40 again
    assert jobs.check_unlisted_activities(_user_id()) == {"removed": 0, "kept": 1, "left": 0}
    assert _marked() == set()


async def test_one_strava_answers_but_stravalib_cant_read_is_kept(
    client, auth_headers, fake, async_queue
):
    """Strava has it, so it stays, unmarked, and the check doesn't fail."""
    from pydantic import ValidationError

    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)
    fake.missing.discard(2)
    _failing_on(fake, ValidationError.from_exception_data("DetailedActivity", []), 2)
    jobs.sync_strava_activities(_user_id(), full=True)
    assert jobs.check_unlisted_activities(_user_id()) == {"removed": 0, "kept": 1, "left": 0}
    assert _stored() == {1, 2, 30}
    assert _marked() == set()


async def test_a_check_deletes_only_what_is_still_marked(client, auth_headers, fake, async_queue):
    """A sync listed it again between the mark and the check: Strava's 404 then is a blip, and
    it stays."""
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)
    jobs.sync_strava_activities(_user_id(), full=True)
    real = fake.get_activity

    def listed_meanwhile(activity_id, include_all_efforts=False):
        with sync_session() as s:  # as a sync's upsert would
            row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 2)).one()
            row.unlisted_at = None
            s.add(row)
            s.commit()
        return real(activity_id, include_all_efforts)

    fake.get_activity = listed_meanwhile
    assert jobs.check_unlisted_activities(_user_id())["removed"] == 0
    assert _stored() == {1, 2, 30}


async def test_with_forgetting_off_syncs_mark_and_delete_nothing(
    client, auth_headers, fake, queue, monkeypatch
):
    monkeypatch.setattr(get_settings(), "strava_forget_unlisted", False)
    await _link(client, auth_headers, fake)
    _drop(fake, 2, 30)
    assert jobs.sync_strava_activities(_user_id(), full=True)["unlisted"] == 0
    assert _stored() == {1, 2, 30}
    assert _marked() == set()
    assert count(queue.connection, counters.ACTIVITIES_REMOVED, by="sync") == 0


async def test_a_check_does_nothing_once_forgetting_is_turned_off(
    client, auth_headers, fake, async_queue, monkeypatch
):
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)
    jobs.sync_strava_activities(_user_id(), full=True)
    monkeypatch.setattr(get_settings(), "strava_forget_unlisted", False)
    assert jobs.check_unlisted_activities(_user_id())["removed"] == 0
    assert _stored() == {1, 2, 30}
    assert not any(c[0] == "get_activity" for c in fake.calls)


async def test_an_incremental_sync_marks_only_within_its_window(client, auth_headers, fake, queue):
    await _link(client, auth_headers, fake)
    _drop(fake, 2, 30)
    jobs.sync_strava_activities(_user_id())
    # 2 started within the window it listed; 30 is older, so it can't tell (the nightly full
    # sync will).
    assert _stored() == {1, 30}
    assert count(queue.connection, counters.ACTIVITIES_REMOVED, by="sync") == 1
    assert ("get_activity", 2) in fake.calls  # asked Strava before deleting
    assert ("get_activity", 30) not in fake.calls


async def test_an_incremental_sync_keeps_one_moved_out_of_its_window(
    client, auth_headers, fake, queue
):
    """Its start was moved on Strava to before the window, so the window doesn't list it,
    though Strava still has it: asked about, it's kept, with its new start."""
    await _link(client, auth_headers, fake)
    moved = make_activity(2, days_ago=20)
    fake.activities = [moved if a["id"] == 2 else a for a in fake.activities]
    assert jobs.sync_strava_activities(_user_id())["unlisted"] == 1
    assert _stored() == {1, 2, 30}
    assert _marked() == set()
    with sync_session() as s:
        row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 2)).one()
    assert row.start_date < datetime.now(UTC) - timedelta(days=19)


async def test_a_mark_outlives_the_window(client, auth_headers, fake, async_queue):
    """What an incremental sync marked is checked even after it has left every later window,
    and a later sync's count includes it (so it queues a check for it)."""
    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)
    jobs.sync_strava_activities(_user_id())
    with sync_session() as s:  # 2 has since aged out of the window
        row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 2)).one()
        row.start_date = datetime.now(UTC) - timedelta(days=60)
        s.add(row)
        s.commit()
    assert jobs.sync_strava_activities(_user_id())["unlisted"] == 1
    assert jobs.check_unlisted_activities(_user_id())["removed"] == 1
    assert _stored() == {1, 30}


async def test_a_sync_that_fails_partway_marks_nothing(client, auth_headers, fake, queue):
    await _link(client, auth_headers, fake)
    _drop(fake, 30)
    fake.fail_after = 1  # Strava fails after listing one
    with pytest.raises(exc.Fault):
        jobs.sync_strava_activities(_user_id(), full=True)
    assert _stored() == {1, 2, 30}  # it never listed everything, so nothing goes
    assert _marked() == set()


async def test_a_resumed_full_sync_keeps_what_its_first_attempt_listed(
    client, auth_headers, fake, queue, monkeypatch
):
    monkeypatch.setattr(strava, "BATCH_SIZE", 1)  # each activity committed on its own
    fake.fail_after = 1  # the first sync stores only 1 (newest first), then fails
    await _link(client, auth_headers, fake)
    assert _stored() == {1}
    fake.fail_after = None
    result = jobs.sync_strava_activities(_user_id(), full=True)
    assert result["resumed_before"] is not None  # it listed only what's older than 1 ...
    assert result["unlisted"] == 0
    assert _stored() == {1, 2, 30}  # ... and kept 1, which the first attempt listed


async def test_rows_from_before_seen_at_are_kept_once_listed(client, auth_headers, fake, queue):
    await _link(client, auth_headers, fake)
    with sync_session() as s:  # as rows stored before 0.35.0 are
        for row in s.exec(select(StravaActivity)):
            row.seen_at = None
            s.add(row)
        s.commit()
    assert jobs.sync_strava_activities(_user_id(), full=True)["unlisted"] == 0
    with sync_session() as s:
        assert all(row.seen_at is not None for row in s.exec(select(StravaActivity)))


async def test_failed_checks_retried_by_hand_go_back_through_the_claim(
    client, auth_headers, fake, async_queue
):
    from app.services import jobs as job_service

    await _link_and_sync(client, auth_headers, fake)
    _drop(fake, 2)
    jobs.sync_strava_activities(_user_id(), full=True)
    job = next(j for j in async_queue.get_jobs() if j.func == jobs.check_unlisted_activities)
    async_queue.remove(job)
    async_queue.failed_job_registry.add(job, ttl=600)
    async_queue.connection.delete(jobs.strava_unlisted_key(_user_id()))
    assert job_service.retry_failed(async_queue, "strava_unlisted") == 1
    checks = [j for j in async_queue.get_jobs() if j.func == jobs.check_unlisted_activities]
    assert len(checks) == 1
    assert async_queue.connection.get(jobs.strava_unlisted_key(_user_id())) is not None


async def test_webhook_deletes_are_counted(client, auth_headers, fake, queue):
    await _link(client, auth_headers, fake)
    _drop(fake, 1)
    fake.missing.add(1)  # Strava confirms it's gone
    event = {"object_type": "activity", "aspect_type": "delete", "object_id": 1}
    jobs.handle_strava_event({**event, "owner_id": fake.athlete_id})
    assert _stored() == {2, 30}
    assert count(queue.connection, counters.ACTIVITIES_REMOVED, by="webhook") == 1


# --- Revoked from Strava's side ------------------------------------------------------------


async def test_a_sync_that_finds_access_revoked_unlinks_and_deletes(
    client, auth_headers, fake, queue
):
    await _link(client, auth_headers, fake)
    user_id = _user_id()
    fake.revoked = True
    result = jobs.sync_strava_activities(user_id)
    assert "unlinked" in result
    assert _stored() == set()
    with sync_session() as s:
        assert s.exec(select(StravaAccount)).first() is None
    assert ("get_athlete", None) in fake.calls  # checked with Strava first
    redis = queue.connection
    assert count(redis, counters.STRAVA_SYNCS, kind="incremental", result="revoked") == 1


async def test_with_unlinking_off_a_revoked_sync_just_fails(
    client, auth_headers, fake, queue, monkeypatch
):
    monkeypatch.setattr(get_settings(), "strava_unlink_if_revoked", False)
    await _link(client, auth_headers, fake)
    fake.revoked = True
    with pytest.raises(exc.AccessUnauthorized):
        jobs.sync_strava_activities(_user_id())
    assert _stored() == {1, 2, 30}
    assert ("get_athlete", None) not in fake.calls  # didn't even ask Strava
    with sync_session() as s:
        assert s.exec(select(StravaAccount)).first() is not None


async def test_a_refusal_strava_doesnt_confirm_keeps_everything(client, auth_headers, fake, queue):
    """A 400 from listing looks like a revoked grant, but GET /athlete still works: the sync
    fails (and is retried) and nothing is deleted."""
    await _link(client, auth_headers, fake)
    refused = exc.Fault("400 Bad Request")
    refused.response = SimpleNamespace(status_code=400)  # type: ignore[attr-defined]
    fake.list_error = refused
    with pytest.raises(exc.Fault):
        jobs.sync_strava_activities(_user_id())
    assert _stored() == {1, 2, 30}
    assert count(queue.connection, counters.STRAVA_SYNCS, kind="incremental", result="error") == 1


# --- The nightly syncs ---------------------------------------------------------------------


@pytest.fixture
def webhook_off(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "strava_webhook_enabled", False)
    monkeypatch.setattr(get_settings(), "strava_nightly_syncs", True)


def test_nightly_syncs_are_off_by_default():
    assert type(get_settings()).model_fields["strava_nightly_syncs"].default is False


async def test_nightly_syncs_start_once_a_night_after_2am_only_when_on_without_the_webhook(
    async_queue, monkeypatch
):
    monkeypatch.setattr(get_settings(), "timezone", NY)
    before = datetime(2026, 12, 9, 6, 30, tzinfo=UTC)  # 01:30 in New York
    after = datetime(2026, 12, 9, 7, 30, tzinfo=UTC)  # 02:30
    monkeypatch.setattr(get_settings(), "strava_webhook_enabled", False)
    assert not jobs.maybe_start_nightly_syncs(async_queue, after)  # not turned on
    monkeypatch.setattr(get_settings(), "strava_nightly_syncs", True)
    monkeypatch.setattr(get_settings(), "strava_webhook_enabled", True)
    assert not jobs.maybe_start_nightly_syncs(async_queue, after)  # the webhook is on
    monkeypatch.setattr(get_settings(), "strava_webhook_enabled", False)
    assert not jobs.maybe_start_nightly_syncs(async_queue, before)
    assert jobs.maybe_start_nightly_syncs(async_queue, after)
    assert not jobs.maybe_start_nightly_syncs(async_queue, after.replace(hour=20))  # done today
    [job] = async_queue.get_jobs()
    assert job.func_name == "app.worker.jobs.nightly_syncs"
    assert tuple(job.args) == ("2026-12-09",) and job.retries_left == jobs.SYNC_RETRY.max
    assert jobs.maybe_start_nightly_syncs(async_queue, after + timedelta(days=1))
    assert count(async_queue.connection, counters.NIGHTLY_SYNCS_STARTED) == 2


async def test_if_queueing_fails_the_next_run_tries_again(async_queue, monkeypatch, webhook_off):
    at = datetime(2026, 12, 9, 12, tzinfo=UTC)
    real = jobs.enqueue

    def broken(*args, **kwargs):
        raise ConnectionError("redis went away")

    monkeypatch.setattr(jobs, "enqueue", broken)
    with pytest.raises(ConnectionError):
        jobs.maybe_start_nightly_syncs(async_queue, at)
    monkeypatch.setattr(jobs, "enqueue", real)
    assert jobs.maybe_start_nightly_syncs(async_queue, at)


async def test_worker_maintenance_starts_them(async_queue, monkeypatch, webhook_off):
    monkeypatch.setattr(get_settings(), "timezone", NY)
    monkeypatch.setattr("app.core.time.now", lambda: datetime(2026, 12, 9, 4, tzinfo=NY))
    TerminatorWorker([async_queue], connection=async_queue.connection).run_maintenance_tasks()
    assert "app.worker.jobs.nightly_syncs" in [j.func_name for j in async_queue.get_jobs()]


async def test_failing_nightly_syncs_dont_stop_maintenance(async_queue, monkeypatch):
    def broken(queue, now=None):
        raise RuntimeError("database down")

    trickles: list[bool] = []
    monkeypatch.setattr(jobs, "maybe_start_nightly_syncs", broken)
    monkeypatch.setattr(
        "app.worker.followups.maybe_start_trickle", lambda q, now=None: trickles.append(True)
    )
    TerminatorWorker([async_queue], connection=async_queue.connection).run_maintenance_tasks()
    assert trickles  # the trickle check still ran


async def test_the_nightly_syncs_fully_sync_every_account(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    _drop(fake, 30)  # deleted on Strava, beyond any incremental sync's window
    assert jobs.nightly_syncs("2026-12-09") == {"queued": 1, "already_running": 0}
    assert _stored() == {1, 2}  # the test queue ran the full sync inline
