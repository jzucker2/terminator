"""GET /changes: what changed since the phone app's last pull (activities, measurements, days,
gear and injuries), what was deleted (recorded by triggers), when it has to start again
(`reset`), and the worker clearing old deletion records."""

from datetime import UTC, date, datetime, timedelta

import fakeredis
import pytest
from sqlalchemy import text
from sqlmodel import col, delete, select

from app.core import counters
from app.core.db import sync_session
from app.models import (
    AppleHealthDaily,
    AppleHealthMeasurement,
    Deletion,
    StravaActivity,
    StravaGear,
)
from app.services import changes
from tests.test_activities import _add, _user_id
from tests.test_counters import count

API = "/api/v1/changes"
START = datetime(2026, 12, 1, 7, tzinfo=UTC)


def _age(hours: int = 2) -> None:
    """Make everything stored look as if it last changed `hours` ago, so it's before the
    next cursor's overlap."""
    statements = (
        "UPDATE strava_activities SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE apple_health_measurements SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE apple_health_daily SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE injuries SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE injury_check_ins SET created_at = now() - make_interval(hours => :h)",
        "UPDATE exercises SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE workouts SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE deletions SET deleted_at = now() - make_interval(hours => :h)",
    )
    with sync_session() as s:
        for statement in statements:
            s.exec(text(statement).bindparams(h=hours))
        s.commit()


async def _pull(client, headers, since: str | None = None) -> dict:
    r = await client.get(API, headers=headers, params={"since": since} if since else {})
    assert r.status_code == 200, r.text
    return r.json()


async def _cursor(client, headers) -> str:
    """A cursor now, with everything before it aged out of its overlap, for a phone that has
    pulled everything (the first pull after a `reset` sends the lists once more)."""
    _age()
    first = await _pull(client, headers)
    assert first["reset"] is True
    return (await _pull(client, headers, first["cursor"]))["cursor"]


def _measurement(value: float = 70.0, sample: str = "s1") -> AppleHealthMeasurement:
    with sync_session() as s:
        row = AppleHealthMeasurement(
            user_id=_user_id(),
            kind="weight",
            value=value,
            measured_at=START,
            source="health",
            sample_id=sample,
        )
        s.add(row)
        s.commit()
        s.refresh(row)
        return row


def _day(day: date, kind: str = "steps", value: float = 9000) -> None:
    with sync_session() as s:
        s.add(AppleHealthDaily(user_id=_user_id(), kind=kind, day=day, value=value))
        s.commit()


async def test_without_a_cursor_start_again(client, auth_headers):
    _add(_user_id(), 1, START)
    first = await _pull(client, auth_headers)
    assert first["reset"] is True and first["cursor"]
    assert first["activities"] == [] and first["gear"] is None and first["injuries"] is None
    # Not one of ours: start again too.
    for since in ("nonsense", "eyJ2Ijo5fQ", "x" * 999):
        assert (await _pull(client, auth_headers, since))["reset"] is True
    assert (
        await client.get(API, params={"since": "x" * 1001}, headers=auth_headers)
    ).status_code == 422
    assert (await client.get(API)).status_code == 401


async def test_a_cursor_older_than_the_deletions_kept_starts_again(client, auth_headers):
    cursor = changes.Cursor.decode(await _cursor(client, auth_headers))
    assert cursor is not None
    old = changes.Cursor(cursor.at - changes.KEEP, cursor.basis, cursor.gear, cursor.injuries)
    assert (await _pull(client, auth_headers, old.encode()))["reset"] is True
    recent = changes.Cursor(
        cursor.at - timedelta(days=29), cursor.basis, cursor.gear, cursor.injuries
    )
    assert (await _pull(client, auth_headers, recent.encode()))["reset"] is False


async def test_activities_changed_and_deleted(client, auth_headers):
    user = _user_id()
    kept = _add(user, 1, START, name="Morning Run")
    renamed = _add(user, 2, START - timedelta(days=1))
    deleted = _add(user, 3, START - timedelta(days=2))
    cursor = await _cursor(client, auth_headers)
    quiet = await _pull(client, auth_headers, cursor)
    assert quiet["reset"] is False and quiet["activities"] == []
    assert quiet["deleted"] == {
        "activities": [],
        "measurements": [],
        "days": [],
        "check_ins": [],
        "exercises": [],
        "workouts": [],
    }
    with sync_session() as s:  # renamed here (the ORM moves updated_at, as renames do)
        row = s.get(StravaActivity, renamed)
        assert row is not None
        row.local_name = "Hill reps"
        s.add(row)
        s.commit()
    with sync_session() as s:
        s.exec(delete(StravaActivity).where(col(StravaActivity.id) == deleted))
        s.commit()
    new = _add(user, 4, START + timedelta(days=1), name="Morning Run")
    got = await _pull(client, auth_headers, cursor)
    assert [a["id"] for a in got["activities"]] == [str(new), str(renamed)]  # newest first
    assert got["activities"][1]["local_name"] == "Hill reps"
    # As GET /activities says.
    assert got["activities"][0]["missing"] == ["shoes", "name", "stretch"]
    assert got["deleted"]["activities"] == [str(deleted)]
    assert str(kept) not in {a["id"] for a in got["activities"]}
    # The next cursor still sees what changed in the last few minutes (the overlap): store
    # by id, and seeing one twice is harmless.
    again = await _pull(client, auth_headers, got["cursor"])
    assert {a["id"] for a in again["activities"]} == {str(new), str(renamed)}


async def test_measurements_and_days(client, auth_headers):
    gone = _measurement(70.0, "a")
    _day(date(2026, 12, 1))
    _day(date(2026, 12, 2))
    cursor = await _cursor(client, auth_headers)
    new = _measurement(71.0, "b")
    _day(date(2026, 12, 2), kind="flights_climbed", value=12)  # a day with another total
    r = await client.delete(f"/api/v1/apple-health/measurements/{gone.id}", headers=auth_headers)
    assert r.status_code == 204
    r = await client.delete("/api/v1/apple-health/daily/2026-12-01", headers=auth_headers)
    assert r.status_code == 204
    got = await _pull(client, auth_headers, cursor)
    assert [m["id"] for m in got["measurements"]] == [str(new.id)]
    assert [d["day"] for d in got["days"]] == ["2026-12-02"]
    assert got["days"][0]["steps"] == 9000 and got["days"][0]["flights_climbed"] == 12  # whole
    assert got["deleted"]["measurements"] == [str(gone.id)]
    assert got["deleted"]["days"] == ["2026-12-01"]


async def test_a_day_deleted_and_sent_again_is_in_both(client, auth_headers):
    _day(date(2026, 12, 1))
    cursor = await _cursor(client, auth_headers)
    await client.delete("/api/v1/apple-health/daily/2026-12-01", headers=auth_headers)
    _day(date(2026, 12, 1), value=500)
    got = await _pull(client, auth_headers, cursor)
    assert got["deleted"]["days"] == ["2026-12-01"]  # applied first
    assert [(d["day"], d["steps"]) for d in got["days"]] == [("2026-12-01", 500)]


async def test_gear_and_injuries_whole_when_changed(client, auth_headers):
    cursor = await _cursor(client, auth_headers)
    quiet = await _pull(client, auth_headers, cursor)
    assert quiet["gear"] is None and quiet["injuries"] is None
    with sync_session() as s:
        s.add(
            StravaGear(
                user_id=_user_id(),
                athlete_id=4242,
                strava_id="g1",
                kind="shoe",
                name="Trail shoes",
                fetched_at=START,
            )
        )
        s.commit()
    r = await client.post(
        "/api/v1/injuries",
        headers=auth_headers,
        json={"name": "Sprained ankle", "started_on": "2026-12-01"},
    )
    injury = r.json()["id"]
    got = await _pull(client, auth_headers, cursor)
    assert [g["strava_id"] for g in got["gear"]] == ["g1"]
    assert [i["id"] for i in got["injuries"]] == [injury]
    # A check-in changes the list (its latest check-in); deleting the injury empties it.
    later = got["cursor"]
    await client.post(
        f"/api/v1/injuries/{injury}/check-ins", headers=auth_headers, json={"pain": 3}
    )
    got = await _pull(client, auth_headers, later)
    assert got["gear"] is None and got["injuries"][0]["last_check_in"]["pain"] == 3
    # Deleting a check-in that isn't the latest leaves the list as it was, but still sends it,
    # so the app fetches that injury's check-ins again.
    first = got["injuries"][0]["last_check_in"]["id"]
    later = got["cursor"]
    await client.post(
        f"/api/v1/injuries/{injury}/check-ins", headers=auth_headers, json={"pain": 1}
    )
    later = (await _pull(client, auth_headers, later))["cursor"]
    r = await client.delete(f"/api/v1/injuries/{injury}/check-ins/{first}", headers=auth_headers)
    assert r.status_code == 204
    got = await _pull(client, auth_headers, later)
    assert got["injuries"] is not None and got["injuries"][0]["last_check_in"]["pain"] == 1
    later = got["cursor"]
    await client.delete(f"/api/v1/injuries/{injury}", headers=auth_headers)
    assert (await _pull(client, auth_headers, later))["injuries"] == []


async def test_a_list_changed_while_the_phone_pulls_everything(client, auth_headers):
    """An injury added after the cursor, pulled, then deleted: the list is what it was, but not
    what the phone has. So it's sent once more after a `reset`."""
    first = await _pull(client, auth_headers)
    injury = await _injury(client, auth_headers)  # ... and the phone pulls GET /injuries
    await client.delete(f"/api/v1/injuries/{injury}", headers=auth_headers)
    got = await _pull(client, auth_headers, first["cursor"])
    assert got["injuries"] == [] and got["gear"] == [] and got["reset"] is False
    got = await _pull(client, auth_headers, got["cursor"])
    assert got["injuries"] is None and got["gear"] is None


async def _injury(client, headers, name: str = "Sprained ankle") -> str:
    r = await client.post(
        "/api/v1/injuries", headers=headers, json={"name": name, "started_on": "2026-12-01"}
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _check_in(client, headers, injury: str, pain: int, on: str = "2026-12-02") -> str:
    r = await client.post(
        f"/api/v1/injuries/{injury}/check-ins",
        headers=headers,
        json={"pain": pain, "checked_on": on},
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def test_check_ins_added_and_deleted(client, auth_headers):
    ankle = await _injury(client, auth_headers)
    knee = await _injury(client, auth_headers, "Runner's knee")
    old = await _check_in(client, auth_headers, ankle, 5)
    gone = await _check_in(client, auth_headers, ankle, 4)
    cursor = await _cursor(client, auth_headers)
    quiet = await _pull(client, auth_headers, cursor)
    assert quiet["check_ins"] == [] and quiet["deleted"]["check_ins"] == []
    r = await client.delete(f"/api/v1/injuries/{ankle}/check-ins/{gone}", headers=auth_headers)
    assert r.status_code == 204
    later = await _check_in(client, auth_headers, knee, 2, on="2026-12-03")
    earlier = await _check_in(client, auth_headers, ankle, 3)
    got = await _pull(client, auth_headers, cursor)
    # As GET /injuries/{id} gives them (newest first), each with its injury.
    assert [(c["id"], c["injury_id"]) for c in got["check_ins"]] == [
        (later, knee),
        (earlier, ankle),
    ]
    detail = (await client.get(f"/api/v1/injuries/{ankle}", headers=auth_headers)).json()
    assert {**detail["check_ins"][0], "injury_id": ankle} == got["check_ins"][1]
    assert got["deleted"]["check_ins"] == [gone]
    assert old not in {c["id"] for c in got["check_ins"]}
    # The injuries are still sent, for the app's 0.16.0 (it fetches the check-ins again).
    assert got["injuries"] is not None


async def test_an_injurys_check_ins_go_with_it(client, auth_headers):
    """Deleting an injury deletes its check-ins without listing them: the injury leaving the
    list says so."""
    ankle = await _injury(client, auth_headers)
    await _check_in(client, auth_headers, ankle, 5)
    await _check_in(client, auth_headers, ankle, 4)
    cursor = await _cursor(client, auth_headers)
    r = await client.delete(f"/api/v1/injuries/{ankle}", headers=auth_headers)
    assert r.status_code == 204
    got = await _pull(client, auth_headers, cursor)
    assert got["injuries"] == [] and got["deleted"]["check_ins"] == []
    with sync_session() as s:
        assert s.exec(select(Deletion)).all() == []


async def test_too_many_check_ins_start_again(client, auth_headers, monkeypatch):
    ankle = await _injury(client, auth_headers)
    first = await _check_in(client, auth_headers, ankle, 5)
    second = await _check_in(client, auth_headers, ankle, 4)
    cursor = await _cursor(client, auth_headers)
    monkeypatch.setattr(changes, "MAX_ITEMS", 1)
    await _check_in(client, auth_headers, ankle, 3)
    assert (await _pull(client, auth_headers, cursor))["reset"] is False
    await _check_in(client, auth_headers, ankle, 2)
    assert (await _pull(client, auth_headers, cursor))["reset"] is True
    # Deleted ones likewise.
    cursor = await _cursor(client, auth_headers)
    for check_in in (first, second):
        r = await client.delete(
            f"/api/v1/injuries/{ankle}/check-ins/{check_in}", headers=auth_headers
        )
        assert r.status_code == 204
    assert (await _pull(client, auth_headers, cursor))["reset"] is True


async def test_presets_changing_refetches_activities(client, auth_headers):
    cursor = await _cursor(client, auth_headers)
    assert (await _pull(client, auth_headers, cursor))["refetch_activities"] is False
    r = await client.put(
        "/api/v1/users/me/name-presets/WeightTraining",
        headers=auth_headers,
        json={"names": ["Leg day"]},
    )
    assert r.status_code == 200
    assert (await _pull(client, auth_headers, cursor))["refetch_activities"] is True


async def test_too_much_changed_starts_again(client, auth_headers, monkeypatch):
    cursor = await _cursor(client, auth_headers)
    monkeypatch.setattr(changes, "MAX_ITEMS", 1)
    _add(_user_id(), 1, START)
    assert (await _pull(client, auth_headers, cursor))["reset"] is False
    _add(_user_id(), 2, START)
    assert (await _pull(client, auth_headers, cursor))["reset"] is True


async def test_only_your_own(client, auth_headers):
    from tests.test_bug_reports import _other_headers
    from tests.test_web import other_client

    _add(_user_id(), 1, START)
    async with await other_client(client._transport.app) as other:
        theirs = await _other_headers(other)
        cursor = (await _pull(other, theirs))["cursor"]
        got = await _pull(other, theirs, cursor)
        assert got["activities"] == [] and got["gear"] == []  # once more after a `reset`
        # Nor anyone else's check-ins, added or deleted.
        cursor = await _cursor(other, theirs)
        ankle = await _injury(client, auth_headers)
        check_in = await _check_in(client, auth_headers, ankle, 3)
        r = await client.delete(
            f"/api/v1/injuries/{ankle}/check-ins/{check_in}", headers=auth_headers
        )
        assert r.status_code == 204
        await _check_in(client, auth_headers, ankle, 2)
        got = await _pull(other, theirs, cursor)
        assert got["check_ins"] == [] and got["deleted"]["check_ins"] == []
        assert got["injuries"] is None


async def test_deleting_an_account_leaves_no_records(client, auth_headers):
    _add(_user_id(), 1, START)
    _day(date(2026, 12, 1))
    await _check_in(client, auth_headers, await _injury(client, auth_headers), 3)
    r = await client.request(
        "DELETE", "/api/v1/users/me", headers=auth_headers, json={"password": "hunter2hunter2"}
    )
    assert r.status_code == 204, r.text
    with sync_session() as s:
        assert s.exec(select(Deletion)).all() == []


async def test_the_worker_clears_old_records(auth_headers):
    user = _user_id()
    _add(user, 1, START)
    _add(user, 2, START)
    with sync_session() as s:
        s.exec(text("DELETE FROM strava_activities"))
        s.commit()
        s.exec(
            text(
                "UPDATE deletions SET deleted_at = now() - interval '31 days' "
                "WHERE id = (SELECT min(id) FROM deletions)"
            )
        )
        s.commit()
    redis = fakeredis.FakeRedis()
    with sync_session() as s:
        assert changes.purge(s, redis) == 1
        assert changes.purge(s, redis) is None  # not again within the hour
        assert len(s.exec(select(Deletion)).all()) == 1
    assert count(redis, counters.DELETIONS_PURGED) == 1


async def test_a_failed_purge_tries_again_next_time(auth_headers):
    redis = fakeredis.FakeRedis()

    class Broken:
        def exec(self, *args, **kwargs):
            raise RuntimeError("database down")

    with pytest.raises(RuntimeError):
        changes.purge(Broken(), redis)  # type: ignore[arg-type]
    assert not redis.exists(changes.PURGE_KEY)
    with sync_session() as s:
        assert changes.purge(s, redis) == 0
