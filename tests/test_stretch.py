"""The post-run stretch: which workouts count, `stretch` in a run's `missing` and the filter
(the same rule in SQL either way), the user's switch and window, the reminder (queued for
later, checked again when it runs, counted), and GET /changes sending runs again when a workout
near them changes. Nothing is sent to Apple (a fake APNs)."""

import uuid
from datetime import timedelta

import pytest
from rq.job import Job
from rq.registry import ScheduledJobRegistry
from sqlmodel import col, delete, select

from app.core import counters
from app.core.db import sync_session
from app.models import Deletion, Device, ServerSetting, StravaActivity, User
from app.services import push, server_settings
from app.worker import followups
from tests.test_activities import _add, _user_id, other_headers  # noqa: F401 (a fixture)
from tests.test_changes import _cursor, _pull
from tests.test_conditions import NOW
from tests.test_counters import count
from tests.test_push import START, fake_apns, public_key  # noqa: F401 (fixtures)
from tests.test_sync_once import async_queue  # noqa: F401 (a fixture)

API = "/api/v1"
RUN = {"name": "Tempo", "gear_id": "g2", "elapsed_time_s": 3600}  # shoes and a name: only stretch


def _setup(**kwargs: object) -> uuid.UUID:
    from tests.test_push import _setup as push_setup

    return push_setup(stretch=True, **kwargs)  # type: ignore[arg-type]


def _set(**values: object) -> None:
    with sync_session() as s:
        user = s.get(User, _user_id())
        for key, value in values.items():
            setattr(user, key, value)
        s.add(user)
        s.commit()


def _run(strava_id: int = 1, start=START - timedelta(hours=2), **extra) -> uuid.UUID:
    return _add(_user_id(), strava_id, start, **{**RUN, **extra})


async def _missing(client, headers, activity_id: uuid.UUID) -> list[str]:
    r = await client.get(f"{API}/activities/{activity_id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["missing"]


# --- What counts ---------------------------------------------------------------------------

RUN_START = START - timedelta(hours=6)
RUN_END = RUN_START + timedelta(hours=1)


@pytest.mark.parametrize(
    ("after", "workout", "stretched"),
    [
        (timedelta(minutes=10), {"name": "Post Run Stretch"}, True),
        (timedelta(minutes=10), {"name": "evening STRETCHING"}, True),  # case, a longer word
        (timedelta(minutes=10), {"name": "Gym", "preset_name": "Post Run Stretch"}, True),
        (timedelta(minutes=10), {"name": "Evening Workout", "local_name": "Stretch"}, True),
        (timedelta(minutes=10), {"name": "Stretch", "local_name": "Leg Day"}, False),  # renamed
        (timedelta(minutes=10), {"name": "Leg Day"}, False),
        (timedelta(minutes=10), {"name": "Stretch", "sport_type": "WeightTraining"}, True),
        (timedelta(minutes=10), {"name": "Stretch", "sport_type": "Yoga"}, False),  # workouts only
        (timedelta(minutes=10), {"name": "Stretch", "sport_type": "Run"}, False),
        (timedelta(hours=2, minutes=59), {"name": "Stretch"}, True),  # inside 3 hours of the end
        (timedelta(hours=3, minutes=1), {"name": "Stretch"}, False),
        (-timedelta(minutes=30), {"name": "Stretch"}, True),  # during the run: after it began
        (-timedelta(hours=1, minutes=5), {"name": "Stretch"}, False),  # before the run
    ],
)
async def test_what_counts_as_the_stretch(client, auth_headers, after, workout, stretched):
    _setup()
    run = _run(start=RUN_START)
    _add(_user_id(), 2, RUN_END + after, **{"sport_type": "Workout", **workout})
    assert await _missing(client, auth_headers, run) == ([] if stretched else ["stretch"])
    # The filter says the same (one rule in SQL, either way).
    r = await client.get(f"{API}/activities", headers=auth_headers, params={"missing": "stretch"})
    assert (str(run) in {a["id"] for a in r.json()["items"]}) is not stretched


async def test_another_users_stretch_doesnt_count(client, auth_headers, other_headers):
    _setup()
    run = _run(start=RUN_START)
    with sync_session() as s:
        other = s.exec(select(User).where(User.email == "other@example.com")).one()
    _add(other.id, 2, RUN_END, sport_type="Workout", name="Stretch")
    assert await _missing(client, auth_headers, run) == ["stretch"]


async def test_the_window_and_the_switch_are_the_users(client, auth_headers):
    _setup()
    run = _run(start=RUN_START)
    _add(_user_id(), 2, RUN_END + timedelta(hours=8), sport_type="Workout", name="Stretch")
    assert await _missing(client, auth_headers, run) == ["stretch"]
    r = await client.patch(
        f"{API}/users/me/preferences", json={"stretch_window_h": 12}, headers=auth_headers
    )
    assert r.status_code == 200 and r.json()["stretch_window_h"] == 12
    assert await _missing(client, auth_headers, run) == []
    r = await client.patch(
        f"{API}/users/me/preferences",
        json={"stretch_window_h": 3, "stretch_reminders": False},
        headers=auth_headers,
    )
    assert r.json()["stretch_reminders"] is False
    assert await _missing(client, auth_headers, run) == []  # off: no run misses one
    r = await client.get(f"{API}/activities", headers=auth_headers, params={"missing": "stretch"})
    assert r.json()["items"] == []
    for bad in (0, 13, "three"):
        r = await client.patch(
            f"{API}/users/me/preferences", json={"stretch_window_h": bad}, headers=auth_headers
        )
        assert r.status_code == 422, bad


async def test_on_by_default_with_a_three_hour_window(client, auth_headers):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert (me["stretch_reminders"], me["stretch_window_h"]) == (True, 3)
    assert me["run_stretch_notified_at"] is None


async def test_the_filter_agrees_with_each_runs_missing(client, auth_headers):
    """`activities.missing_clause` and `push.gaps` for stretch, with the others, over runs
    with and without one, and other sports."""
    _setup()
    user_id = _user_id()
    day = timedelta(days=1)
    for n in range(4):
        _run(10 + n, start=RUN_START - n * day, name="Morning Run" if n % 2 else "Tempo")
        if n < 2:
            _add(user_id, 20 + n, RUN_END - n * day, sport_type="Workout", name="Stretch")
    _add(user_id, 30, RUN_START, sport_type="Workout", name="Evening Weight Training")
    _add(user_id, 31, RUN_START, sport_type="Ride", name="Morning Ride")
    r = await client.get(f"{API}/activities", headers=auth_headers, params={"limit": 200})
    everything = {a["id"]: a["missing"] for a in r.json()["items"]}
    assert sum("stretch" in m for m in everything.values()) == 2
    for kinds in (["stretch"], ["stretch", "name"], ["shoes", "stretch", "preset"]):
        expected = {i for i, gaps in everything.items() if set(gaps) & set(kinds)}
        r = await client.get(
            f"{API}/activities", headers=auth_headers, params={"missing": kinds, "limit": 200}
        )
        assert {a["id"] for a in r.json()["items"]} == expected, kinds
        r = await client.get(
            f"{API}/activities/count", headers=auth_headers, params={"missing": kinds}
        )
        assert r.json()["count"] == len(expected)
    # As a notification would say it.
    with sync_session() as s:
        user = s.get(User, user_id)
        for activity in s.exec(select(StravaActivity)):
            found = [m.value for m in push.missing(s, user, activity)]
            assert found == everything[str(activity.id)]


async def test_home_lists_a_run_missing_its_stretch(client, auth_headers, clock):
    _setup()
    clock(NOW)
    run = _run()
    r = await client.get(f"{API}/home", headers=auth_headers, params={"tz": "UTC"})
    assert [(a["id"], a["missing"]) for a in r.json()["needs_doing"]] == [(str(run), ["stretch"])]


# --- The reminder ----------------------------------------------------------------------------


def _new_run(**extra) -> uuid.UUID:
    run = _run(**extra)
    followups.new_activities(_user_id(), [run])
    return run


async def test_a_run_gets_a_reminder_when_theres_no_stretch(auth_headers, fake_apns, in_worker):
    _setup()
    run = _new_run(name="Hill reps")
    (body,) = fake_apns.bodies()  # it has shoes and a name: only the reminder
    assert body["aps"]["category"] == "terminator.run.stretch"
    assert body["aps"]["alert"] == {"title": "Hill reps", "body": "Time for your post-run stretch."}
    ours = body["terminator"]
    assert ours == {
        "v": push.PAYLOAD_VERSION,
        "event": "activity.stretch",
        "activity_id": str(run),
        "sport_type": "Run",
        "missing": ["stretch"],
    }
    (request,) = fake_apns.requests
    assert request.headers["apns-collapse-id"] == f"{run}:stretch"
    with sync_session() as s:
        assert s.get(User, _user_id()).run_stretch_notified_at is not None
    redis = followups.get_queue().connection
    assert count(redis, counters.STRETCH_REMINDERS, result="sent") == 1


@pytest.mark.parametrize(
    ("change", "result"),
    [
        ("stretched", "stretched"),
        ("late", "too_late"),
        ("off", "off"),
        ("notifications_off", "off"),
        ("switch_off", "off"),
        ("ride", "not_eligible"),
        ("gone", "gone"),
        ("no_device", "no_device"),
    ],
)
async def test_the_reminder_checks_again_when_it_runs(
    auth_headers, fake_apns, in_worker, change, result
):
    _setup()
    run = _run()  # ended an hour ago: due, its window open for two more hours
    with sync_session() as s:
        if change == "stretched":
            s.add(
                StravaActivity(
                    user_id=_user_id(),
                    strava_id=2,
                    sport_type="Workout",
                    name="Stretch",
                    start_date=START,
                    raw={},
                )
            )
        elif change == "late":
            s.get(StravaActivity, run).start_date = NOW - timedelta(hours=5)
        elif change == "ride":
            s.get(StravaActivity, run).sport_type = "Ride"
        elif change == "gone":
            s.delete(s.get(StravaActivity, run))
        elif change == "switch_off":
            s.merge(ServerSetting(key=server_settings.PUSH, value=False))
        elif change == "no_device":
            s.exec(delete(Device))
        s.commit()
    if change == "off":
        _set(stretch_reminders=False)
    elif change == "notifications_off":
        _set(notify_new_activities=False)
    assert followups.send_stretch_reminder(str(run)) == result
    assert fake_apns.requests == []
    redis = followups.get_queue().connection
    assert count(redis, counters.STRETCH_REMINDERS, result=result) == 1


async def test_a_failure_is_retried_and_counted(auth_headers, fake_apns, in_worker):
    _setup()
    run = _run()
    fake_apns.answers = [(503, "ServiceUnavailable")]
    with pytest.raises(push.apns.ApnsUnavailableError):
        followups.send_stretch_reminder(str(run))
    redis = followups.get_queue().connection
    assert count(redis, counters.STRETCH_REMINDERS, result="unavailable") == 1
    assert followups.send_stretch_reminder(str(run)) == "sent"


def _queued(monkeypatch) -> list[tuple[uuid.UUID, object]]:
    found: list[tuple[uuid.UUID, object]] = []

    def queue(q, activity_id, user_id, at):
        found.append((activity_id, at))
        return True

    monkeypatch.setattr(followups, "queue_stretch_reminder", queue)
    return found


async def test_a_new_run_queues_its_reminder_for_later(auth_headers, fake_apns, monkeypatch):
    _setup()
    queued = _queued(monkeypatch)
    # Ended 10 minutes ago: an hour after its end.
    run = _new_run(start=NOW - timedelta(minutes=70))
    assert queued == [(run, NOW + timedelta(minutes=50))]
    # A shorter window: halfway through it.
    _set(stretch_window_h=1)
    other = _new_run(strava_id=2, start=NOW - timedelta(minutes=70))
    assert queued[1] == (other, NOW - timedelta(minutes=10) + timedelta(minutes=30))


@pytest.mark.parametrize(
    ("setup", "extra"),
    [
        ({"opted_in": False}, {}),  # notifications off
        ({}, {"start": NOW - timedelta(hours=5)}),  # its window already passed
        ({}, {"sport_type": "Workout", "name": "Leg Day"}),
    ],
)
async def test_whats_not_queued(auth_headers, fake_apns, monkeypatch, setup, extra):
    _setup(**setup)
    queued = _queued(monkeypatch)
    _new_run(**extra)
    assert queued == []


async def test_nothing_queued_with_the_stretch_off(auth_headers, fake_apns, monkeypatch):
    _setup()
    _set(stretch_reminders=False)
    queued = _queued(monkeypatch)
    _new_run()
    assert queued == []


async def test_the_reminder_is_scheduled_with_the_push_limit_and_retries(queue, monkeypatch):
    seen: dict = {}

    def enqueue(q, job_id, func, *args, **kwargs):
        seen.update(kwargs, job_id=job_id, func=func)

    monkeypatch.setattr(followups, "enqueue_unless_active", enqueue)
    activity_id = uuid.uuid4()
    later = NOW + timedelta(hours=1)
    monkeypatch.setattr(followups.server_time, "now", lambda: NOW)
    followups.queue_stretch_reminder(queue, activity_id, uuid.uuid4(), later)
    assert seen["job_id"] == f"push-stretch-{activity_id}"
    assert seen["func"] is followups.send_stretch_reminder
    assert (seen["at"], seen["retry"], seen["rate_limit"]) == (
        later,
        followups.PUSH_RETRY,
        followups.PUSH_LIMIT,
    )
    followups.queue_stretch_reminder(queue, activity_id, uuid.uuid4(), NOW - timedelta(minutes=1))
    assert seen["at"] is None  # its time has passed: now


async def test_on_a_real_queue_its_scheduled_and_waits(auth_headers, fake_apns, async_queue):
    """With the worker's queue (not the inline test one): scheduled for its time, nothing sent
    yet, and asking again while it waits queues no second one."""
    _setup()
    run = _run(start=NOW - timedelta(minutes=70))  # due in 50 minutes
    followups.new_activities(_user_id(), [run])
    job_id = followups.stretch_job_id(run)
    registry = ScheduledJobRegistry(queue=async_queue)
    assert job_id in registry.get_job_ids()
    assert registry.get_scheduled_time(job_id) == NOW + timedelta(minutes=50)
    assert fake_apns.requests == []
    assert followups.queue_stretch_reminder(async_queue, run, _user_id(), NOW) is False


async def test_it_waits_for_the_runs_details(auth_headers, fake_apns, async_queue, in_worker):
    """Due while the run's details job (the device, for Garmin's attribution) is still queued:
    handed over to a job that waits for it, as the run's own notification does."""
    _setup()
    run = _run(start=NOW - timedelta(minutes=70), device_name=None)
    followups.new_activities(_user_id(), [run])
    details = followups.details_job_id(run)
    assert Job.fetch(details, connection=async_queue.connection).get_status() == "queued"
    assert followups.send_stretch_reminder(str(run)) == "waiting"
    waiting = Job.fetch(
        followups.stretch_after_details_job_id(run), connection=async_queue.connection
    )
    assert waiting.get_status() == "deferred" and waiting.dependency_ids == [details]
    assert waiting.args == (str(run), True)
    assert fake_apns.requests == []
    assert count(async_queue.connection, counters.STRETCH_REMINDERS, result="waiting") == 1
    # Once it has waited, it sends (with the details job still there, it doesn't wait again).
    assert followups.send_stretch_reminder(str(run), True) == "sent"


async def test_it_waits_for_details_that_moved_to_their_other_id(
    auth_headers, fake_apns, async_queue, in_worker
):
    """A details job that waited for Strava's daily reads continues as `details-<id>-later`:
    the reminder waits for that one."""
    _setup()
    run = _run(start=NOW - timedelta(minutes=70), device_name=None)
    later = followups.details_job_ids(run)[1]
    assert followups.queue_details(async_queue, run, _user_id(), job_id=later)
    assert followups.send_stretch_reminder(str(run)) == "waiting"
    waiting = Job.fetch(
        followups.stretch_after_details_job_id(run), connection=async_queue.connection
    )
    assert waiting.dependency_ids == [later]
    assert fake_apns.requests == []


async def test_a_runs_own_notifications_dont_go_for_a_stretch_alone(auth_headers, fake_apns):
    """Shoes and a name: only the stretch is missing, and that's the reminder's, not theirs."""
    _setup()
    run = _run()
    with sync_session() as s:
        activity = s.get(StravaActivity, run)
        user = s.get(User, activity.user_id)
        assert push.missing(s, user, activity) == [push.Missing.stretch]
        assert push.build(s, user, activity, can_write=True) == "nothing_missing"


def test_every_result_starts_at_zero():
    import fakeredis

    values = counters.read(fakeredis.FakeRedis())
    results = {
        s.labels["result"] for s in values.samples if s.counter is counters.STRETCH_REMINDERS
    }
    assert results == set(counters.FOLLOWUP_RESULTS["stretch"])


async def test_the_settings_page_saves_the_switch_and_window(client):
    from tests.test_web import csrf, signup

    await signup(client)
    page = await client.get("/settings")
    assert 'id="stretch"' in page.text and 'name="stretch_window_h"' in page.text
    token = csrf(client)
    r = await client.post("/settings/stretch", data={"csrf": token, "stretch_window_h": "6"})
    assert r.status_code == 303 and r.headers["location"].endswith("#stretch")
    me = await client.get("/settings")
    assert '<option value="6" selected>' in me.text
    with sync_session() as s:
        user = s.exec(select(User)).one()
        assert (user.stretch_reminders, user.stretch_window_h) == (False, 6)
    r = await client.post(
        "/settings/stretch",
        data={"csrf": token, "stretch_window_h": "13", "stretch_reminders": "true"},
    )
    assert r.status_code == 422


# --- GET /changes ------------------------------------------------------------------------------


async def test_changes_sends_a_run_again_when_a_workout_near_it_changes(client, auth_headers):
    _setup()
    run = _run(start=RUN_START)
    far = _run(2, start=RUN_START - timedelta(days=2))
    cursor = await _cursor(client, auth_headers)
    stretch = _add(_user_id(), 3, RUN_END + timedelta(minutes=5), sport_type="Workout", name="x")
    got = await _pull(client, auth_headers, cursor)
    # The run, though it didn't change; the workout itself; never the run days before.
    assert {a["id"] for a in got["activities"]} == {str(run), str(stretch)}
    assert str(far) not in {a["id"] for a in got["activities"]}

    # Renamed to a stretch: the run's `missing` changed.
    cursor = await _cursor(client, auth_headers)
    with sync_session() as s:
        s.get(StravaActivity, stretch).local_name = "Stretch"
        s.commit()
    got = await _pull(client, auth_headers, cursor)
    sent = {a["id"]: a["missing"] for a in got["activities"]}
    assert sent == {str(run): [], str(stretch): ["preset"]}  # the workout: not a preset

    # Deleted: the deletion records its start, and the run comes again, missing it.
    cursor = await _cursor(client, auth_headers)
    with sync_session() as s:
        s.exec(delete(StravaActivity).where(col(StravaActivity.id) == stretch))
        s.commit()
        (recorded,) = s.exec(select(Deletion).where(Deletion.item == str(stretch)))
        assert recorded.at == RUN_END + timedelta(minutes=5)
    got = await _pull(client, auth_headers, cursor)
    assert [(a["id"], a["missing"]) for a in got["activities"]] == [(str(run), ["stretch"])]
    assert got["deleted"]["activities"] == [str(stretch)]


async def test_changes_sends_a_run_again_when_its_stretch_moves_away(client, auth_headers):
    """Strava moved the stretch's start out of the run's window: only its old start says which
    run lost it (a `moved` record, not a deletion)."""
    _setup()
    run = _run(start=RUN_START)
    stretch = _add(_user_id(), 3, RUN_END + timedelta(minutes=5), sport_type="Workout", name="S")
    with sync_session() as s:
        s.get(StravaActivity, stretch).local_name = "Stretch"
        s.commit()
    cursor = await _cursor(client, auth_headers)
    with sync_session() as s:
        s.get(StravaActivity, stretch).start_date = RUN_END + timedelta(days=2)
        s.commit()
        (moved,) = s.exec(select(Deletion).where(Deletion.kind == "moved"))
        assert (moved.item, moved.at) == (str(stretch), RUN_END + timedelta(minutes=5))
    got = await _pull(client, auth_headers, cursor)
    sent = {a["id"]: a["missing"] for a in got["activities"]}
    assert sent == {str(run): ["stretch"], str(stretch): ["preset"]}
    assert got["deleted"]["activities"] == []  # moved, not deleted
    # An edit that leaves the start alone records nothing.
    with sync_session() as s:
        s.get(StravaActivity, stretch).name = "Still a stretch"
        s.commit()
        assert len(list(s.exec(select(Deletion).where(Deletion.kind == "moved")))) == 1


async def test_changes_refetches_when_the_window_or_switch_changes(client, auth_headers):
    _setup()
    for change in ({"stretch_window_h": 5}, {"stretch_reminders": False}):
        cursor = await _cursor(client, auth_headers)
        r = await client.patch(f"{API}/users/me/preferences", json=change, headers=auth_headers)
        assert r.status_code == 200
        assert (await _pull(client, auth_headers, cursor))["refetch_activities"] is True
    cursor = await _cursor(client, auth_headers)
    assert (await _pull(client, auth_headers, cursor))["refetch_activities"] is False


async def test_changes_with_the_stretch_off_sends_only_what_changed(client, auth_headers):
    _setup()
    _set(stretch_reminders=False)
    _run(start=RUN_START)
    cursor = await _cursor(client, auth_headers)
    stretch = _add(_user_id(), 3, RUN_END, sport_type="Workout", name="Stretch")
    got = await _pull(client, auth_headers, cursor)
    assert [a["id"] for a in got["activities"]] == [str(stretch)]
