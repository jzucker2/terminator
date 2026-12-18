"""Two notifications that aren't about one new activity, each off until the user turns it on:
a Strava sync the user started finishing (`notify_sync_done`), and a daily reminder to check in
on a current injury (`check_in_reminders`, at `check_in_reminder_hour`), started by the worker's
maintenance once an hour."""

import uuid
from datetime import date, datetime, timedelta

import fakeredis
import httpx
import pytest
from rq import Queue
from sqlmodel import select

from app.core import counters
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import Device, Injury, InjuryCheckIn, ServerSetting, User
from app.services import apns, push, server_settings, strava
from app.worker import followups, jobs
from tests.fakes import FakeStrava, make_activity
from tests.test_activities import _user_id
from tests.test_conditions import NOW
from tests.test_counters import count
from tests.test_push import TOKEN, _setup, fake_apns, public_key  # noqa: F401 (fixtures)
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"
# Days are the server's (TIMEZONE, UTC in tests): NOW is 18:00 on 7 December 2026.
TODAY = NOW.date()
AT_19 = NOW.replace(hour=19)


def _sync_dones(fake_apns) -> list[dict]:
    return [p["terminator"] for p in fake_apns.bodies() if p["terminator"]["event"] == "sync.done"]


def _check_ins(fake_apns) -> list[dict]:
    return [
        p["terminator"] for p in fake_apns.bodies() if p["terminator"]["event"] == "injury.check_in"
    ]


def _set(**fields) -> None:
    with sync_session() as s:
        user = s.get(User, _user_id())
        for name, value in fields.items():
            setattr(user, name, value)
        s.add(user)
        s.commit()


def _user() -> User:
    with sync_session() as s:
        user = s.get(User, _user_id())
        assert user is not None
        return user


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    """Strava with two old activities (too old for a new activity's notifications)."""
    f = FakeStrava([make_activity(1, days_ago=30), make_activity(2, days_ago=40)])
    monkeypatch.setattr(strava, "new_client", f)
    return f


# --- A sync finishing ----------------------------------------------------------------------


async def test_a_sync_the_user_started_says_when_its_done(
    client, auth_headers, fake, fake_apns, in_worker
):
    """Turned on by itself (new activities' notifications off): a sync from the API tells the
    phone it's done and what it found, and notes when."""
    _setup(opted_in=False)
    _set(notify_sync_done=True)
    r = await client.post(f"{API}/strava/sync", headers=auth_headers)
    assert r.status_code == 202, r.text
    # The first sync is a full one (none has completed yet), whatever was asked.
    assert _sync_dones(fake_apns) == [
        {"v": push.PAYLOAD_VERSION, "event": "sync.done", "full": True, "new_activities": 2}
    ]
    assert len(fake_apns.bodies()) == 1  # no new activity's: they're off (and old)
    assert _user().sync_done_notified_at == NOW
    redis = followups.counter_redis()
    assert count(redis, counters.SYNC_DONE_NOTIFICATIONS, result="sent") == 1

    # The next finds nothing new, and says so.
    await client.post(f"{API}/strava/sync", headers=auth_headers)
    (*_, last) = _sync_dones(fake_apns)
    assert (last["full"], last["new_activities"]) == (False, 0)
    body = fake_apns.bodies()[-1]["aps"]["alert"]
    assert body == {"title": "Strava sync done", "body": "New activities: 0."}


async def test_linking_strava_and_the_web_apps_sync_button_say_so_too(client, fake, fake_apns):
    """Linking Strava (its first sync, of everything) and the Sync button on Integrations are
    syncs the user started too."""
    await signup(client)
    _set(notify_sync_done=True)
    with sync_session() as s:
        s.add(
            Device(
                user_id=_user_id(), name="Phone", platform="ios", push_token=TOKEN, last_seen_at=NOW
            )
        )
        s.commit()
    await link_strava(client)
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client)})
    assert r.status_code == 303
    assert [(d["full"], d["new_activities"]) for d in _sync_dones(fake_apns)] == [
        (True, 2),
        (False, 0),
    ]


async def test_off_by_default_and_never_for_nightly_syncs(client, auth_headers, fake, fake_apns):
    _setup()
    assert _user().notify_sync_done is False
    await client.post(f"{API}/strava/sync", headers=auth_headers)
    assert _sync_dones(fake_apns) == []

    # Turned on: a nightly sync (or anything else the user didn't start) still says nothing.
    _set(notify_sync_done=True)
    jobs.nightly_syncs("2026-12-07")
    jobs.sync_strava_activities(str(_user_id()), True)
    assert _sync_dones(fake_apns) == []


async def test_a_sync_that_fails_says_nothing(client, auth_headers, fake, fake_apns):
    _setup(opted_in=False)
    _set(notify_sync_done=True)
    fake.fail_after = 1
    with pytest.raises(Exception):  # noqa: B017 (whatever Strava's failure, the sync fails)
        jobs.sync_strava_activities(str(_user_id()), False, True)
    assert _sync_dones(fake_apns) == []


async def test_a_retried_sync_counts_what_every_attempt_found(
    auth_headers, fake, fake_apns, monkeypatch
):
    """The first attempt stores a batch, then Strava fails; the retry finds only the rest new,
    but the sync found both, and says so."""
    _setup(opted_in=False)
    _set(notify_sync_done=True)
    monkeypatch.setattr(strava, "BATCH_SIZE", 1)  # each activity stored as it comes

    class TheSyncJob:
        id = "sync-job-1"

        def __init__(self) -> None:
            self.meta: dict = {}

        def save_meta(self) -> None:
            pass

    monkeypatch.setattr(jobs, "get_current_job", lambda: TheSyncJob())
    fake.fail_after = 1
    with pytest.raises(Exception):  # noqa: B017 (whatever Strava's failure, the sync fails)
        jobs.sync_strava_activities(str(_user_id()), False, True)
    assert _sync_dones(fake_apns) == []
    fake.fail_after = None
    assert jobs.sync_strava_activities(str(_user_id()), False, True)["new"] == 1
    assert [d["new_activities"] for d in _sync_dones(fake_apns)] == [2]
    assert followups.get_queue().connection.get(followups.sync_new_key("sync-job-1")) is None


def test_each_sync_gets_its_own_notification():
    """One still waiting (rate-limited, retrying) doesn't swallow a later sync's."""
    queue = Queue("default", connection=fakeredis.FakeRedis())  # jobs wait: nothing runs
    user_id = uuid.uuid4()
    assert followups.queue_sync_done(queue, user_id, "sync-a", True, 3)
    assert followups.queue_sync_done(queue, user_id, "sync-b", False, 1)
    assert not followups.queue_sync_done(queue, user_id, "sync-b", False, 1)  # the same sync
    waiting = sorted(job.args[1:] for job in queue.get_jobs())
    assert waiting == [(False, 1), (True, 3)]


async def test_unlinking_strava_forgets_when_one_was_sent_but_not_check_ins(
    client, auth_headers, fake, fake_apns
):
    """When a sync-done notification was sent comes from Strava; a check-in reminder's
    doesn't."""
    _setup(opted_in=False)
    _set(notify_sync_done=True, check_in_notified_at=NOW)
    await client.post(f"{API}/strava/sync", headers=auth_headers)
    assert _user().sync_done_notified_at == NOW
    r = await client.delete(f"{API}/strava/account", headers=auth_headers)
    assert r.status_code in (200, 204), r.text
    user = _user()
    assert (user.sync_done_notified_at, user.check_in_notified_at) == (None, NOW)


# --- Check-in reminders --------------------------------------------------------------------


def _injury(started: date, ended: date | None = None, checked: list[date] = ()) -> uuid.UUID:
    with sync_session() as s:
        injury = Injury(
            user_id=_user_id(), name="Sprained ankle", started_on=started, ended_on=ended
        )
        s.add(injury)
        s.flush()
        for day in checked:
            s.add(InjuryCheckIn(injury_id=injury.id, checked_on=day, pain=3))
        s.commit()
        return injury.id


def _reminders_on(hour: int = 19) -> None:
    _setup(opted_in=False)
    _set(check_in_reminders=True, check_in_reminder_hour=hour)


def _maintenance(queue, clock, when: datetime) -> bool:
    clock(when)
    return followups.maybe_start_check_in_reminders(queue, when)


async def test_a_reminder_at_the_users_hour(auth_headers, fake_apns, queue, clock, in_worker):
    _reminders_on(hour=19)
    ankle = _injury(TODAY - timedelta(days=3))
    knee = _injury(TODAY - timedelta(days=10))
    _injury(TODAY - timedelta(days=5), checked=[TODAY])  # checked in on today
    _injury(TODAY - timedelta(days=9), ended=TODAY - timedelta(days=1))  # over
    _injury(TODAY + timedelta(days=1))  # not started yet

    assert _maintenance(queue, clock, NOW.replace(hour=18, minute=30))
    assert _check_ins(fake_apns) == []  # not its hour yet
    assert _maintenance(queue, clock, NOW.replace(hour=19, minute=1))
    # Those without a check-in today, oldest first, and never their names.
    assert _check_ins(fake_apns) == [
        {
            "v": push.PAYLOAD_VERSION,
            "event": "injury.check_in",
            "day": TODAY.isoformat(),
            "injury_ids": [str(knee), str(ankle)],
        }
    ]
    alert = fake_apns.bodies()[-1]["aps"]["alert"]
    assert alert == {"title": "Injury check-in", "body": "How are you feeling today?"}
    assert "Sprained" not in str(fake_apns.bodies())
    assert _user().check_in_notified_at == NOW.replace(hour=19, minute=1)
    redis = followups.counter_redis()
    assert count(redis, counters.CHECK_IN_REMINDERS, result="sent") == 1

    # Once an hour, and once a day: a second run in the hour queues nothing, the next hour's
    # finds it sent, and the next day's sends again.
    assert not _maintenance(queue, clock, NOW.replace(hour=19, minute=30))
    assert _maintenance(queue, clock, NOW.replace(hour=20, minute=1))
    assert len(_check_ins(fake_apns)) == 1
    assert _maintenance(queue, clock, NOW.replace(hour=19, minute=1) + timedelta(days=1))
    assert len(_check_ins(fake_apns)) == 2


async def test_a_missed_hour_sends_it_later_that_day(auth_headers, fake_apns, queue, clock):
    """No worker at 19:00: the first look after (any later hour that day) finds it due."""
    _reminders_on(hour=19)
    _injury(TODAY - timedelta(days=3))
    assert _maintenance(queue, clock, NOW.replace(hour=22, minute=40))
    assert len(_check_ins(fake_apns)) == 1


async def test_not_when_checked_in_off_or_nowhere_to_send(auth_headers, fake_apns, queue, clock):
    _reminders_on(hour=7)
    injury = _injury(TODAY - timedelta(days=3))
    # Off (the default), checked in already, no phone: none.
    _set(check_in_reminders=False)
    with sync_session() as s:
        assert push.check_in_due(s, AT_19) == []
    _set(check_in_reminders=True)
    with sync_session() as s:
        s.add(InjuryCheckIn(injury_id=injury, checked_on=TODAY, feeling="better"))
        s.commit()
        assert push.check_in_due(s, AT_19) == []
        # A check-in from yesterday doesn't count for today.
        s.exec(select(InjuryCheckIn)).one().checked_on = TODAY - timedelta(days=1)
        s.commit()
        assert push.check_in_due(s, AT_19) == [(_user_id(), TODAY)]
        s.exec(select(Device)).one().push_token = None
        s.commit()
        assert push.check_in_due(s, AT_19) == []


async def test_the_job_checks_again_when_it_runs(auth_headers, fake_apns, queue, clock, in_worker):
    """Queued, then the day ends (a retry past midnight), or they check in, or a reminder went
    meanwhile, or notifications are turned off for everyone: nothing is sent."""
    _reminders_on(hour=7)
    injury = _injury(TODAY - timedelta(days=3))
    redis = followups.counter_redis()
    clock(NOW + timedelta(days=1))
    assert followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat()) == "too_late"
    clock(NOW)
    with sync_session() as s:
        s.add(ServerSetting(key=server_settings.PUSH, value=False))
        s.commit()
    assert followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat()) == "off"
    with sync_session() as s:
        s.delete(s.get(ServerSetting, server_settings.PUSH))
        s.add(InjuryCheckIn(injury_id=injury, checked_on=TODAY, pain=1))
        s.commit()
    assert followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat()) == "checked_in"
    _set(check_in_notified_at=NOW - timedelta(hours=1))
    assert followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat()) == "already_sent"
    assert _check_ins(fake_apns) == []
    for result in ("too_late", "off", "checked_in", "already_sent"):
        assert count(redis, counters.CHECK_IN_REMINDERS, result=result) == 1


async def test_a_retry_reaches_the_phone_apple_couldnt(
    auth_headers, fake_apns, queue, clock, monkeypatch
):
    """One phone takes it, Apple can't be reached for the other: the job raises to retry, and
    its retry sends to both (the first phone's copy is replaced) rather than finding it sent.
    Another job that day (the day's claim lost) still finds it sent."""
    _reminders_on(hour=7)
    _injury(TODAY - timedelta(days=3))
    with sync_session() as s:
        s.add(
            Device(
                user_id=_user_id(),
                name="iPad",
                platform="ios",
                push_token="cd" * 32,
                last_seen_at=NOW,
            )
        )
        s.commit()
    fake_apns.answers = [(200, None), httpx.ConnectError("no route")]
    with pytest.raises(apns.ApnsUnavailableError):
        followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat())
    assert _user().check_in_notified_at == NOW  # the first phone took it
    assert len(_check_ins(fake_apns)) == 2

    class Retried:
        retries_left = followups.PUSH_RETRY.max - 1

    monkeypatch.setattr(followups, "get_current_job", lambda: Retried())
    assert followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat()) == "sent"
    assert len(_check_ins(fake_apns)) == 4
    assert {r.headers["apns-collapse-id"] for r in fake_apns.requests} == {"check-in"}

    monkeypatch.setattr(followups, "get_current_job", lambda: None)
    assert followups.send_check_in_reminder(str(_user_id()), TODAY.isoformat()) == "already_sent"
    assert len(_check_ins(fake_apns)) == 4


async def test_only_with_apns_set_up(auth_headers, queue, clock, monkeypatch):
    """Without APNs, maintenance queues nothing each hour."""
    _reminders_on(hour=0)
    _injury(TODAY - timedelta(days=3))
    monkeypatch.setattr(get_settings(), "apns_key", None)
    assert not _maintenance(queue, clock, NOW)
    assert queue.connection.keys("push:check-in:*") == []


async def test_a_round_is_queued_once_whatever_fails(
    auth_headers, fake_apns, queue, clock, monkeypatch
):
    """If queueing the round fails, its hour's key goes, so the next maintenance run tries
    again; if queueing one user's reminder fails, that user's claim goes too."""
    _reminders_on(hour=0)
    _injury(TODAY - timedelta(days=3))

    def broken(*args, **kwargs):
        raise RuntimeError("redis down")

    real = followups.enqueue
    monkeypatch.setattr(followups, "enqueue", broken)
    with pytest.raises(RuntimeError):
        _maintenance(queue, clock, NOW)
    assert queue.connection.keys("push:check-in:*") == []
    monkeypatch.setattr(followups, "enqueue", real)
    monkeypatch.setattr(followups, "enqueue_unless_active", broken)
    with pytest.raises(RuntimeError):
        followups.queue_check_in_reminders(TODAY.isoformat(), 19)
    assert not queue.connection.exists(followups.check_in_user_key(TODAY.isoformat(), _user_id()))


async def test_the_hour_and_switches_over_the_api(client, auth_headers):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert (me["notify_sync_done"], me["check_in_reminders"], me["check_in_reminder_hour"]) == (
        False,
        False,
        19,
    )
    update = {"notify_sync_done": True, "check_in_reminders": True, "check_in_reminder_hour": 7}
    r = await client.patch(f"{API}/users/me/preferences", json=update, headers=auth_headers)
    assert {k: r.json()[k] for k in update} == update
    for hour in (-1, 24):
        r = await client.patch(
            f"{API}/users/me/preferences",
            json={"check_in_reminder_hour": hour},
            headers=auth_headers,
        )
        assert r.status_code == 422


async def test_the_settings_page(client):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'name="check_in_reminders" value="true" checked' not in page
    assert '<option value="19" selected>19:00</option>' in page
    r = await client.post(
        "/settings/notifications",
        data={
            "notify_sync_done": "true",
            "check_in_reminders": "true",
            "check_in_reminder_hour": "8",
            "csrf": csrf(client),
        },
    )
    assert r.headers["location"] == "/settings?msg=notifications_saved#notifications"
    user = _user()
    assert (user.notify_sync_done, user.check_in_reminders, user.check_in_reminder_hour) == (
        True,
        True,
        8,
    )
    # Saving the form without the hour (an old page) keeps it.
    await client.post("/settings/notifications", data={"csrf": csrf(client)})
    assert _user().check_in_reminder_hour == 8
