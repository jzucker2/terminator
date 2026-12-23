"""GET /changes for exercises, workouts and routines: what's sent when one changes, when another
thing changes how it looks (an exercise's name, an activity going), and when it's too much."""

import base64
import json
import uuid

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import Deletion, StravaActivity
from app.services import changes, exercise_library, routines
from tests.test_activities import _add as _activity
from tests.test_activities import _user_id
from tests.test_changes import API, START, _age, _cursor, _pull
from tests.test_routines import API as ROUTINES
from tests.test_routines import EXERCISES, _exercise
from tests.test_routines import _add as _routine
from tests.test_web import other_client, signup
from tests.test_workouts import API as WORKOUTS
from tests.test_workouts import CURL, _headers, _log

SET = {"reps": 5, "weight_kg": 40.0}


def _with(*ids) -> list[dict]:
    return [{"exercise_id": str(i), "sets": [SET]} for i in ids]


async def _ok(response) -> dict:
    r = await response
    assert r.status_code in (200, 201, 204), r.text
    return r.json() if r.content else {}


def _ids(items: list[dict]) -> list[str]:
    return [item["id"] for item in items]


async def test_nothing_changed(client, auth_headers):
    await _log(client, auth_headers, entries=_with(CURL))
    await _routine(client, auth_headers)
    await _exercise(client, auth_headers)
    got = await _pull(client, auth_headers, await _cursor(client, auth_headers))
    assert got["exercises"] == got["workouts"] == [] and got["routines"] is None
    assert got["refetch_exercises"] is got["refetch_workouts"] is False


async def test_workouts_changed_and_deleted(client, auth_headers):
    kept, edited, gone = [
        (await _log(client, auth_headers, done_on=f"2026-12-0{n}", entries=_with(CURL)))["id"]
        for n in (1, 2, 3)
    ]
    cursor = await _cursor(client, auth_headers)
    # Only its entries: the workout's own row has nothing new in it.
    body = {"entries": _with(CURL, CURL)}
    await _ok(client.patch(f"{WORKOUTS}/{edited}", headers=auth_headers, json=body))
    await _ok(client.delete(f"{WORKOUTS}/{gone}", headers=auth_headers))
    new = (await _log(client, auth_headers, done_on="2026-12-04"))["id"]
    got = await _pull(client, auth_headers, cursor)
    assert _ids(got["workouts"]) == [new, edited]  # latest first
    assert got["workouts"][1] == await _ok(client.get(f"{WORKOUTS}/{edited}", headers=auth_headers))
    assert got["deleted"]["workouts"] == [gone]
    assert got["exercises"] == [] and got["routines"] is None and not got["reset"]
    assert kept not in str(got)


async def test_a_workout_whose_activity_is_deleted(client, auth_headers):
    """Nothing in the app touches the workout: the database takes the activity off it."""
    activity = _activity(_user_id(), 1, START)
    attached = await _log(client, auth_headers, activity_id=str(activity))
    await _log(client, auth_headers)
    cursor = await _cursor(client, auth_headers)
    with sync_session() as s:
        s.delete(s.get_one(StravaActivity, activity))
        s.commit()
    got = await _pull(client, auth_headers, cursor)
    assert [(w["id"], w["activity_id"]) for w in got["workouts"]] == [(attached["id"], None)]
    assert got["deleted"]["activities"] == [str(activity)]


async def test_an_exercise_of_their_own(client, auth_headers):
    mine = await _exercise(client, auth_headers)
    logged = (await _log(client, auth_headers, entries=_with(mine)))["id"]
    await _log(client, auth_headers, entries=_with(CURL))
    planned = await _routine(client, auth_headers, entries=_with(mine))
    cursor = await _cursor(client, auth_headers)
    url = f"{EXERCISES}/{mine}"
    # What it says of itself: only it.
    await _ok(client.patch(url, headers=auth_headers, json={"description": "Push it."}))
    got = await _pull(client, auth_headers, cursor)
    assert got["exercises"] == [await _ok(client.get(url, headers=auth_headers))]
    assert got["workouts"] == [] and got["routines"] is None
    # Its name: what has it in, too, as they show it.
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Prowler"}))
    got = await _pull(client, auth_headers, cursor)
    assert _ids(got["exercises"]) == [mine]
    assert [(w["id"], w["entries"][0]["name"]) for w in got["workouts"]] == [(logged, "Prowler")]
    assert got["routines"] == (await _ok(client.get(ROUTINES, headers=auth_headers)))["items"]
    named = {r["id"]: r["entries"][0]["name"] for r in got["routines"]}
    assert named[planned["id"]] == "Prowler"
    # Not again with the next cursor, though the exercise is (it's within the overlap).
    got = await _pull(client, auth_headers, got["cursor"])
    assert _ids(got["exercises"]) == [mine]
    assert got["workouts"] == [] and got["routines"] is None
    # Deleted: they say so.
    cursor = await _cursor(client, auth_headers)
    await _ok(client.delete(url, headers=auth_headers))
    got = await _pull(client, auth_headers, cursor)
    assert got["deleted"]["exercises"] == [mine] and got["exercises"] == []
    assert [w["entries"][0]["exercise_deleted"] for w in got["workouts"]] == [True]
    assert [r["entries"][0]["exercise_deleted"] for r in got["routines"] if r["source"] == "own"]


async def test_a_version_of_a_built_in_one(client, auth_headers):
    """Under the library's id throughout; undone, it's sent as it came: the app has only their
    version by then."""
    logged = (await _log(client, auth_headers, entries=_with(CURL)))["id"]
    url = f"{EXERCISES}/{CURL}"
    came = await _ok(client.get(url, headers=auth_headers))
    cursor = await _cursor(client, auth_headers)
    await _ok(client.patch(url, headers=auth_headers, json={"cues": ["Slowly."]}))
    got = await _pull(client, auth_headers, cursor)
    assert [(e["id"], e["source"]) for e in got["exercises"]] == [(str(CURL), "customized")]
    assert got["workouts"] == [] and got["routines"] is None  # it's called what it was
    await _ok(client.patch(url, headers=auth_headers, json={"name": "My curl"}))
    got = await _pull(client, auth_headers, got["cursor"])
    assert [(w["id"], w["entries"][0]["name"]) for w in got["workouts"]] == [(logged, "My curl")]
    assert got["routines"] is not None
    cursor = await _cursor(client, auth_headers)
    await _ok(client.delete(url, headers=auth_headers))
    got = await _pull(client, auth_headers, cursor)
    assert got["exercises"] == [came] and got["deleted"]["exercises"] == []
    assert got["workouts"][0]["entries"][0]["name"] == came["name"]


async def test_routines_whole_when_changed(client, auth_headers):
    first = (await _routine(client, auth_headers))["id"]
    cursor = await _cursor(client, auth_headers)
    url = f"{ROUTINES}/{first}"

    async def sent(cursor: str) -> dict:
        got = await _pull(client, auth_headers, cursor)
        whole = (await _ok(client.get(ROUTINES, headers=auth_headers)))["items"]
        assert got["routines"] == whole
        assert (await _pull(client, auth_headers, got["cursor"]))["routines"] is None
        return got

    await _ok(client.patch(url, headers=auth_headers, json={"note": "Slowly"}))
    got = await sent(cursor)
    await _ok(client.patch(url, headers=auth_headers, json={"entries": _with(CURL)}))
    got = await sent(got["cursor"])
    await _ok(client.delete(url, headers=auth_headers))
    got = await sent(got["cursor"])
    assert {r["source"] for r in got["routines"]} == {"library"}


async def test_too_many_workouts_are_read_again_not_everything(client, auth_headers, monkeypatch):
    monkeypatch.setattr(changes, "MAX_WORKOUTS", 2)
    mine = await _exercise(client, auth_headers)
    logged = [(await _log(client, auth_headers, entries=_with(mine)))["id"] for _ in range(3)]
    cursor = await _cursor(client, auth_headers)
    url = f"{EXERCISES}/{mine}"
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Prowler"}))
    got = await _pull(client, auth_headers, cursor)
    assert got["refetch_workouts"] is True and got["workouts"] == []
    assert got["reset"] is False and _ids(got["exercises"]) == [mine]
    # Once: what changed the names isn't news to the next cursor.
    assert (await _pull(client, auth_headers, got["cursor"]))["refetch_workouts"] is False
    # Exactly as many as are sent; and a deletion is still listed when they aren't.
    cursor = await _cursor(client, auth_headers)
    await _ok(client.delete(f"{WORKOUTS}/{logged[0]}", headers=auth_headers))
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Sled"}))
    got = await _pull(client, auth_headers, cursor)
    assert {*_ids(got["workouts"])} == {*logged[1:]} and got["refetch_workouts"] is False
    await _log(client, auth_headers)
    got = await _pull(client, auth_headers, cursor)
    assert got["refetch_workouts"] is True and got["deleted"]["workouts"] == [logged[0]]


async def test_a_release_that_changes_the_library(client, auth_headers, monkeypatch):
    await _log(client, auth_headers, entries=_with(CURL))
    cursor = await _cursor(client, auth_headers)
    monkeypatch.setattr(exercise_library, "version", lambda: "another")
    got = await _pull(client, auth_headers, cursor)
    assert got["refetch_exercises"] is got["refetch_workouts"] is True
    assert got["routines"] is not None and got["reset"] is False
    cursor = got["cursor"]
    got = await _pull(client, auth_headers, cursor)
    assert got["refetch_exercises"] is got["refetch_workouts"] is False
    monkeypatch.setattr(routines, "version", lambda: "another")  # only the built-in routines
    got = await _pull(client, auth_headers, cursor)
    assert got["routines"] is not None and got["refetch_exercises"] is False


async def test_a_cursor_from_an_older_server(client, auth_headers):
    """Updating the server doesn't start every phone again: only what it didn't have is new."""
    _activity(_user_id(), 1, START)
    cursor = await _cursor(client, auth_headers)
    data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    old = {key: data[key] for key in ("v", "t", "b", "g", "i")}
    since = base64.urlsafe_b64encode(json.dumps(old).encode()).decode().rstrip("=")
    got = await _pull(client, auth_headers, since)
    assert got["reset"] is got["refetch_activities"] is False and got["activities"] == []
    assert got["refetch_exercises"] is got["refetch_workouts"] is True
    assert got["routines"] is not None


async def test_only_your_own(client, app, auth_headers):
    mine = await _exercise(client, auth_headers)
    logged = await _log(client, auth_headers, entries=_with(mine))
    async with await other_client(app) as other:
        await signup(other, email="other@example.com")
        theirs = await _headers(other, "other@example.com")
        await _log(other, theirs, entries=_with(CURL))
        cursor = await _cursor(other, theirs)
        url = f"{EXERCISES}/{mine}"
        await _ok(client.patch(url, headers=auth_headers, json={"name": "Prowler"}))
        await _ok(client.patch(f"{EXERCISES}/{CURL}", headers=auth_headers, json={"name": "Mine"}))
        await _ok(client.delete(url, headers=auth_headers))
        await _ok(client.delete(f"{WORKOUTS}/{logged['id']}", headers=auth_headers))
        await _routine(client, auth_headers)
        got = await _pull(other, theirs, cursor)
    assert got["exercises"] == got["workouts"] == [] and got["routines"] is None
    assert got["deleted"]["exercises"] == got["deleted"]["workouts"] == []


async def test_deleting_an_account_leaves_no_records(client, auth_headers):
    mine = await _exercise(client, auth_headers)
    activity = _activity(_user_id(), 1, START)
    await _log(client, auth_headers, activity_id=str(activity), entries=_with(mine))
    await _routine(client, auth_headers)
    r = await client.request(
        "DELETE", "/api/v1/users/me", headers=auth_headers, json={"password": "hunter2hunter2"}
    )
    assert r.status_code == 204, r.text
    with sync_session() as s:
        assert s.exec(select(Deletion)).all() == []


async def test_a_rename_during_the_pull_and_back(client, auth_headers, monkeypatch):
    """The answer is of one moment: the cursor's names are those it sent, so a change between
    the two reads, undone before the next pull, leaves nothing stale on the phone."""
    mine = await _exercise(client, auth_headers)
    logged = (await _log(client, auth_headers, entries=_with(mine)))["id"]
    planned = (await _routine(client, auth_headers, entries=_with(mine)))["id"]
    cursor = await _cursor(client, auth_headers)
    url = f"{EXERCISES}/{mine}"
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Heavy"}))
    rows = changes._rows

    async def renamed_first(*args):
        await _ok(client.patch(url, headers=auth_headers, json={"name": "Light"}))
        return await rows(*args)

    def named(got: dict) -> dict[str, str]:
        kept = [*got["workouts"], *(got["routines"] or [])]
        return {k["id"]: k["entries"][0]["name"] for k in kept if k["id"] in (logged, planned)}

    monkeypatch.setattr(changes, "_rows", renamed_first)
    got = await _pull(client, auth_headers, cursor)
    monkeypatch.setattr(changes, "_rows", rows)
    phone = named(got)
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Heavy"}))
    phone |= named(await _pull(client, auth_headers, got["cursor"]))
    assert phone == {logged: "Heavy", planned: "Heavy"}


async def test_changed_and_back_while_the_phone_pulls_everything(client, auth_headers):
    """After a `reset` the phone reads the lists later than the cursor was made."""
    mine = await _exercise(client, auth_headers)
    logged = (await _log(client, auth_headers, entries=_with(mine)))["id"]
    _age()
    first = await _pull(client, auth_headers)
    url = f"{EXERCISES}/{mine}"
    routine = (await _routine(client, auth_headers))["id"]
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Prowler"}))
    # ... here it pulls GET /workouts and GET /routines, and then both go back.
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Sled"}))
    await _ok(client.delete(f"{ROUTINES}/{routine}", headers=auth_headers))
    got = await _pull(client, auth_headers, first["cursor"])
    assert [(w["id"], w["entries"][0]["name"]) for w in got["workouts"]] == [(logged, "Sled")]
    assert got["routines"] is not None and routine not in _ids(got["routines"])
    got = await _pull(client, auth_headers, got["cursor"])
    assert got["workouts"] == [] and got["routines"] is None


async def test_an_exercise_come_and_gone_while_the_phone_pulls_everything(client, auth_headers):
    first = await _pull(client, auth_headers)
    mine = await _exercise(client, auth_headers)
    logged = (await _log(client, auth_headers, entries=_with(mine)))["id"]
    _age(0)
    await _ok(client.delete(f"{EXERCISES}/{mine}", headers=auth_headers))
    got = await _pull(client, auth_headers, first["cursor"])
    assert got["deleted"]["exercises"] == [mine]
    assert [(w["id"], w["entries"][0]["exercise_deleted"]) for w in got["workouts"]] == [
        (logged, True)
    ]


async def test_changed_and_back_while_the_phone_pulls_workouts(client, auth_headers, monkeypatch):
    """The same after `refetch_workouts`."""
    monkeypatch.setattr(changes, "MAX_WORKOUTS", 1)
    mine = await _exercise(client, auth_headers)
    for _ in range(2):
        await _log(client, auth_headers, entries=_with(mine))
    cursor = await _cursor(client, auth_headers)
    url = f"{EXERCISES}/{mine}"
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Prowler"}))
    got = await _pull(client, auth_headers, cursor)
    assert got["refetch_workouts"] is True
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Skis"}))
    await _ok(client.patch(url, headers=auth_headers, json={"name": "Prowler"}))
    got = await _pull(client, auth_headers, got["cursor"])
    assert got["refetch_workouts"] is True
    assert (await _pull(client, auth_headers, got["cursor"]))["refetch_workouts"] is False


@pytest.mark.parametrize("path", ["workouts", "exercises"])
async def test_ids_deleted_that_never_reached_the_phone(client, auth_headers, path):
    cursor = await _cursor(client, auth_headers)
    body = {"name": "Sled"}
    made = await _ok(client.post(f"/api/v1/{path}", headers=auth_headers, json=body))
    await _ok(client.delete(f"/api/v1/{path}/{made['id']}", headers=auth_headers))
    got = await _pull(client, auth_headers, cursor)
    assert got["deleted"][path] == [str(uuid.UUID(made["id"]))] and got[path] == []


async def test_a_login_is_needed(client):
    assert (await client.get(API)).status_code == 401
