"""Routines: the built-in ones, the user's own through the API and the pages, and logging a
workout from one."""

import asyncio
import uuid

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import Routine, Workout
from app.models.exercise import ExerciseKind
from app.models.routine import ENTRIES_MAX, SETS_MAX
from app.services import routines
from app.services.exercise_library import library as exercise_library
from app.web.session import CSRF_FIELD
from tests.test_exercises import _Form
from tests.test_web import csrf, other_client, signup
from tests.test_workouts import API as WORKOUTS
from tests.test_workouts import CURL, DOG, _headers, linked, signup_session  # noqa: F401

API = "/api/v1/routines"
EXERCISES = "/api/v1/exercises"
SETS = [{"reps": 8, "weight_kg": 40.0}, {"reps": 8}]
FULL = [
    {"reps": 8, "weight_kg": 40.0, "duration_s": None},
    {"reps": 8, "weight_kg": None, "duration_s": None},
]
PUSH = next(key for key, row in routines.library().items() if row["name"] == "Push day")


async def _add(client, headers, **body) -> dict:
    r = await client.post(API, headers=headers, json={"name": "Mine", **body})
    assert r.status_code == 201, r.text
    return r.json()


async def _exercise(client, headers, name: str = "Sled") -> str:
    r = await client.post(EXERCISES, headers=headers, json={"name": name})
    return r.json()["id"]


def _stored() -> list[Routine]:
    with sync_session() as s:
        return list(s.exec(select(Routine)))


# --- Built in -----------------------------------------------------------------------------


@pytest.mark.no_database
def test_the_built_in_ones():
    """Each entry is an exercise there is, of the kind it says, with sets a workout can have."""
    found = routines.library()
    assert len(found) == len({row["name"] for row in found.values()}) >= 5
    for row in found.values():
        assert 0 < len(row["entries"]) <= ENTRIES_MAX and row["note"]
        for entry in row["entries"]:
            item = exercise_library()[uuid.UUID(entry["exercise_id"])]
            assert item.kind == ExerciseKind(entry["kind"])
            assert 0 < len(entry["sets"]) <= SETS_MAX
    assert str(PUSH) == "7e62145f-6d6a-5e1b-858f-c6228a385039"  # ids never change


async def test_they_can_be_read_but_not_changed(client, auth_headers):
    listed = (await client.get(API, headers=auth_headers)).json()["items"]
    assert [r["name"] for r in listed] == [r["name"] for r in routines.library().values()]
    assert {r["source"] for r in listed} == {"library"}
    sun = next(r for r in listed if r["name"] == "Sun Salutation A")
    assert all("CC BY-SA" in e["attribution"] for e in sun["entries"])
    url = f"{API}/{sun['id']}"
    assert (await client.get(url, headers=auth_headers)).json() == sun
    for method, body in (("PATCH", {"name": "x"}), ("DELETE", None)):
        r = await client.request(method, url, headers=auth_headers, json=body)
        assert r.status_code == 422 and "your own copy" in r.json()["detail"]


async def test_they_show_the_users_version_of_an_exercise(client, auth_headers):
    bench = (await client.get(f"{API}/{PUSH}", headers=auth_headers)).json()["entries"][0]
    url = f"{EXERCISES}/{bench['exercise_id']}"
    await client.patch(url, headers=auth_headers, json={"name": "Bench"})
    entries = (await client.get(f"{API}/{PUSH}", headers=auth_headers)).json()["entries"]
    assert entries[0] == {**bench, "name": "Bench"}


# --- The user's own -----------------------------------------------------------------------


async def test_it_needs_a_login(client):
    assert (await client.get(API)).status_code == 401


async def test_adding_reading_changing_and_deleting(client, auth_headers):
    entries = [
        {"exercise_id": CURL, "sets": SETS, "note": " slow\r\ndown "},
        {"exercise_id": DOG, "sets": [{"duration_s": 60}]},
        {"exercise_id": CURL},
    ]
    made = await _add(client, auth_headers, name="  My   day ", note=" n ", entries=entries)
    assert (made["name"], made["note"], made["source"]) == ("My day", "n", "own")
    first, pose, last = made["entries"]
    assert (first["name"], first["note"], first["sets"]) == ("Barbell Curl", "slow\ndown", FULL)
    assert pose["kind"] == "pose" and "CC BY-SA" in pose["attribution"] and last["sets"] == []
    url = f"{API}/{made['id']}"
    assert (await client.get(url, headers=auth_headers)).json() == made

    changed = (await client.patch(url, headers=auth_headers, json={"note": None})).json()
    assert changed == {**made, "note": None, "updated_at": changed["updated_at"]}
    assert changed["updated_at"] > made["updated_at"]
    r = await client.patch(url, headers=auth_headers, json={"entries": [{"exercise_id": DOG}]})
    assert [e["exercise_id"] for e in r.json()["entries"]] == [DOG]
    assert (r.json()["name"], r.json()["note"]) == ("My day", None)
    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    for method in ("GET", "DELETE", "PATCH"):
        body = {"name": "x"} if method == "PATCH" else None
        r = await client.request(method, url, headers=auth_headers, json=body)
        assert r.status_code == 404


async def test_the_list(client, auth_headers):
    for name in ("banana", "Apple", "cherry"):
        await _add(client, auth_headers, name=name)
    listed = (await client.get(API, headers=auth_headers)).json()["items"]
    assert [r["name"] for r in listed[:4]] == ["Apple", "banana", "cherry", "Push day"]
    for source, count in (("own", 3), ("library", len(routines.library()))):
        r = await client.get(API, headers=auth_headers, params={"source": source})
        assert [i["source"] for i in r.json()["items"]] == [source] * count
    r = await client.get(API, headers=auth_headers, params={"source": "nobody"})
    assert r.status_code == 422


async def test_what_cant_be_saved(client, auth_headers):
    made = await _add(client, auth_headers, entries=[{"exercise_id": CURL, "sets": SETS}])
    one = {"exercise_id": CURL}
    bad = [
        {"name": ""},
        {"name": " \u200b "},
        {"name": "\0"},
        {"name": "x" * 101},
        {"name": None},
        {"note": "x" * 2001},
        {"entries": None},
        {"entries": [one] * (ENTRIES_MAX + 1)},
        {"entries": [{**one, "sets": [{"reps": 1}] * (SETS_MAX + 1)}]},
        {"entries": [{**one, "sets": [{"weight_kg": 5}]}]},
        {"entries": [{**one, "sets": [{"reps": 0}]}]},
        {"entries": [{**one, "note": "x" * 501}]},
        {"entries": [{"exercise_id": str(uuid.uuid4())}]},
    ]
    for body in bad:
        r = await client.patch(f"{API}/{made['id']}", headers=auth_headers, json=body)
        assert r.status_code == 422, body
        r = await client.post(API, headers=auth_headers, json={"name": "New", **body})
        assert r.status_code == 422, body
    r = await client.post(API, headers=auth_headers, json={"name": "x", "client_id": "a\0b"})
    assert r.status_code == 422
    assert (await client.get(f"{API}/{made['id']}", headers=auth_headers)).json() == made
    assert len(_stored()) == 1
    # At the limits is fine, and a NUL is dropped from what's tidied.
    most = [{**one, "sets": [{"reps": 1}] * SETS_MAX, "note": "a\0b"}] * ENTRIES_MAX
    full = await _add(client, auth_headers, name="x" * 100, entries=most)
    assert len(full["entries"]) == ENTRIES_MAX and full["entries"][0]["note"] == "ab"


async def test_sending_one_again(client, auth_headers, monkeypatch):
    monkeypatch.setattr(routines, "MAX_PER_USER", 1)
    made = await _add(client, auth_headers, client_id="one")
    for body in ({"name": "Other"}, {"name": ""}):
        r = await client.post(API, headers=auth_headers, json={**body, "client_id": "one"})
        assert (r.status_code, r.json()) == (200, made)
    r = await client.post(API, headers=auth_headers, json={"name": "x", "client_id": "two"})
    assert r.status_code == 422 and "already have 1" in r.json()["detail"]
    for client_id in ("", "x" * 101):
        body = {"name": "x", "client_id": client_id}
        assert (await client.post(API, headers=auth_headers, json=body)).status_code == 422


@pytest.mark.parametrize(("ids", "codes"), [("aa", [200, 201]), ("ab", [201, 422])])
async def test_two_at_once_at_the_limit(client, auth_headers, monkeypatch, ids, codes):
    monkeypatch.setattr(routines, "MAX_PER_USER", 1)
    sent = [{"name": "x", "client_id": i} for i in ids]
    results = await asyncio.gather(
        *(client.post(API, headers=auth_headers, json=body) for body in sent)
    )
    assert sorted(r.status_code for r in results) == codes and len(_stored()) == 1


async def test_they_are_each_users_own(client, app, auth_headers):
    made = await _add(client, auth_headers, client_id="same")
    async with await other_client(app) as other:
        await signup(other, email="other@example.com")
        theirs = await _headers(other, "other@example.com")
        assert (await _add(other, theirs, client_id="same"))["id"] != made["id"]
        url = f"{API}/{made['id']}"
        for method, body in (("GET", None), ("PATCH", {"name": "x"}), ("DELETE", None)):
            r = await other.request(method, url, headers=theirs, json=body)
            assert r.status_code == 404
        r = await other.post(WORKOUTS, headers=theirs, json={"routine_id": made["id"]})
        assert r.status_code == 422
        assert (await other.get(f"/routines/{made['id']}")).status_code == 404
        # Nor with an exercise of somebody else's.
        mine = await _exercise(client, auth_headers)
        body = {"name": "x", "entries": [{"exercise_id": mine}]}
        assert (await other.post(API, headers=theirs, json=body)).status_code == 422
    assert (await client.get(url, headers=auth_headers)).json() == made


async def test_an_exercise_renamed_then_deleted(client, auth_headers):
    mine = await _exercise(client, auth_headers)
    entry = {"exercise_id": mine, "sets": [{"reps": 5}]}
    made = await _add(client, auth_headers, entries=[entry])
    url = f"{API}/{made['id']}"
    await client.patch(f"{EXERCISES}/{mine}", headers=auth_headers, json={"name": "Prowler"})
    now = (await client.get(url, headers=auth_headers)).json()["entries"][0]
    assert (now["name"], now["exercise_deleted"]) == ("Prowler", False)
    await client.patch(url, headers=auth_headers, json={"note": "x", "entries": [entry]})
    await client.delete(f"{EXERCISES}/{mine}", headers=auth_headers)
    # It can stay, or be there again; another routine can't take it.
    r = await client.patch(url, headers=auth_headers, json={"entries": [entry, entry]})
    assert [(e["name"], e["exercise_deleted"]) for e in r.json()["entries"]] == [
        ("Prowler", True)
    ] * 2
    r = await client.post(API, headers=auth_headers, json={"name": "x", "entries": [entry]})
    assert r.status_code == 422
    # What's logged from it has it too.
    r = await client.post(WORKOUTS, headers=auth_headers, json={"routine_id": made["id"]})
    assert r.status_code == 201, r.text
    assert [(e["name"], e["exercise_deleted"]) for e in r.json()["entries"]] == [
        ("Prowler", True)
    ] * 2


@pytest.mark.parametrize("change", ["details", "sets", "add", "up", "drop"])
async def test_any_change_keeps_the_names_as_they_are_then(client, auth_headers, change):
    """For once an exercise is deleted: also those the change isn't about."""
    await signup_session(client)
    mine = await _exercise(client, auth_headers)
    made = await _add(client, auth_headers, entries=[{"exercise_id": i} for i in (mine, CURL, DOG)])
    first, second, _ = (e["id"] for e in made["entries"])
    await client.patch(f"{EXERCISES}/{mine}", headers=auth_headers, json={"name": "Prowler"})
    url = f"/routines/{made['id']}"
    match change:
        case "details":
            await client.patch(f"/api/v1{url}", headers=auth_headers, json={"name": "New"})
        case "sets":
            await _post(client, f"{url}/entries/{first}", reps="5", weight="", duration_s="")
        case "add":
            await _post(client, f"{url}/entries", exercise_id=mine, entry_id=str(uuid.uuid4()))
        case "up":
            await _post(client, f"{url}/entries/{second}/up")
        case "drop":
            await _post(client, f"{url}/entries/{second}/delete")
    await client.delete(f"{EXERCISES}/{mine}", headers=auth_headers)
    r = await client.get(f"/api/v1{url}", headers=auth_headers)
    logged = await client.post(WORKOUTS, headers=auth_headers, json={"routine_id": made["id"]})
    for entries in (r.json()["entries"], logged.json()["entries"]):
        names = [e["name"] for e in entries if e["exercise_id"] == mine]
        assert names == ["Prowler"] * (2 if change == "add" else 1)


# --- Logging a workout from one -----------------------------------------------------------


def _what(entries: list[dict]) -> list[dict]:
    return [{k: v for k, v in e.items() if k != "id"} for e in entries]


async def test_a_workout_from_a_routine(client, auth_headers):
    entries = [{"exercise_id": CURL, "sets": SETS, "note": "slow"}, {"exercise_id": DOG}]
    made = await _add(client, auth_headers, note="Only for the routine", entries=entries)
    body = {"routine_id": made["id"], "client_id": "w"}
    r = await client.post(WORKOUTS, headers=auth_headers, json=body)
    assert r.status_code == 201, r.text
    logged = r.json()
    assert (logged["name"], logged["note"]) == ("Mine", None)
    assert _what(logged["entries"]) == _what(made["entries"])
    # A copy: neither changes with the other, and a retry gets it back once the routine's gone.
    url = f"{WORKOUTS}/{logged['id']}"
    await client.patch(url, headers=auth_headers, json={"entries": []})
    routine = f"{API}/{made['id']}"
    assert (await client.get(routine, headers=auth_headers)).json() == made
    await client.delete(routine, headers=auth_headers)
    r = await client.post(WORKOUTS, headers=auth_headers, json=body)
    assert (r.status_code, r.json()["id"]) == (200, logged["id"])
    r = await client.post(WORKOUTS, headers=auth_headers, json={"routine_id": made["id"]})
    assert r.status_code == 422 and "routines" in r.json()["detail"]


async def test_from_a_built_in_one_with_another_name(client, auth_headers):
    body = {"routine_id": str(PUSH), "name": "Chest", "done_on": "2026-12-01"}
    logged = (await client.post(WORKOUTS, headers=auth_headers, json=body)).json()
    planned = (await client.get(f"{API}/{PUSH}", headers=auth_headers)).json()
    assert (logged["name"], logged["done_on"]) == ("Chest", "2026-12-01")
    assert _what(logged["entries"]) == _what(planned["entries"])
    for entries in ([{"exercise_id": CURL}], []):  # none is a choice too
        both = {"routine_id": str(PUSH), "entries": entries}
        r = await client.post(WORKOUTS, headers=auth_headers, json=both)
        assert r.status_code == 422 and "not both" in r.text


# --- The pages ----------------------------------------------------------------------------


async def _post(client, url: str, **data):
    return await client.post(url, data={CSRF_FIELD: csrf(client), **data})


async def test_the_pages(client, auth_headers):
    await signup_session(client)
    page = (await client.get("/routines")).text
    assert "None yet" in page and "Sun Salutation A" in page and "CC BY-SA" in page
    form = _Form((await client.get("/routines/new")).text).data
    # Refused, with what was typed still there.
    r = await client.post("/routines", data={**form, "name": " ", "note": "a\r\nb"})
    assert r.status_code == 400 and "Give it a name." in r.text
    again = _Form(r.text).data
    again["note"] = [again["note"][0].replace("\r\r", "\r")]  # as a browser reads it
    assert (again["note"], again["client_id"]) == (["a\r\nb"], form["client_id"])
    r = await client.post("/routines", data={**again, "name": "Arms"})
    url = r.headers["location"].split("?")[0]
    double = await client.post("/routines", data={**again, "name": "Arms"})
    assert double.headers["location"].split("?")[0] == url and len(_stored()) == 1

    picker = (await client.get(f"{url}/add?q=barbell curl")).text
    assert f'action="{url}/entries"' in picker and "← Arms" in picker
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    for exercise, entry in ((CURL, ids[0]), (DOG, ids[1]), (DOG, ids[1])):
        r = await _post(client, f"{url}/entries", exercise_id=exercise, entry_id=entry)
        assert r.status_code == 303
    assert [e["id"] for e in _stored()[0].entries] == ids
    first = f"{url}/entries/{ids[0]}"
    r = await _post(client, first, reps=["8", "8"], weight=["40", ""], duration_s=["", ""])
    assert r.status_code == 303 and _stored()[0].entries[0]["sets"] == SETS
    # Sent back as the page has them, nothing changes: the entry's form, then the details'.
    before = _stored()[0].entries
    page = (await client.get(url)).text
    await client.post(first, data=_Form(page).data)
    details = _Form('class="stack">' + page.split(f'action="{url}" class="stack">', 1)[1]).data
    assert (await client.post(url, data=details)).status_code == 303
    after = _stored()[0]
    assert (after.name, after.note, after.entries) == ("Arms", "a\nb", before)
    r = await _post(client, first, reps=["0"], weight=["7"], duration_s=[""], note="kept")
    assert r.status_code == 400 and 'value="7"' in r.text and "kept" in r.text
    many = ["1"] * (SETS_MAX + 1)
    r = await _post(client, first, reps=many, weight=many, duration_s=many)
    assert r.status_code == 400 and f"At most {SETS_MAX} sets" in r.text
    r = await _post(client, url, name="", note="typed")
    assert r.status_code == 400 and "typed" in r.text

    for change, left in (("up", ids[::-1]), ("up", ids[::-1]), ("delete", ids[:1])):
        await _post(client, f"{url}/entries/{ids[1]}/{change}")
        assert [e["id"] for e in _stored()[0].entries] == left
    r = await _post(client, f"{url}/entries/{ids[1]}/delete")
    assert "routine_entry_gone" in r.headers["location"]
    r = await _post(client, f"{url}/entries", exercise_id=str(uuid.uuid4()), entry_id=ids[1])
    assert "routine_entry_refused" in r.headers["location"]
    assert "routine_deleted" in (await _post(client, f"{url}/delete")).headers["location"]
    for gone in (url, f"{url}/add"):
        assert (await client.get(gone)).status_code == 404
    assert (await _post(client, url, name="x")).status_code == 404


async def test_a_copy_of_a_built_in_one(client, auth_headers):
    await signup_session(client)
    url = f"/routines/{PUSH}"
    page = (await client.get(url)).text
    assert "Make my own copy" in page and "Move up" not in page and "Delete routine" not in page
    for path in ("", "/delete", "/entries/" + str(uuid.uuid4()) + "/up"):
        assert (await _post(client, url + path, name="x")).status_code == 400
    assert (await client.get(f"{url}/add")).status_code == 400
    sent = [await _post(client, f"{url}/copy", client_id="c") for _ in range(2)]  # a double click
    assert len({r.headers["location"] for r in sent}) == 1
    [copy] = _stored()
    built_in = (await client.get(f"{API}/{PUSH}", headers=auth_headers)).json()
    mine = (await client.get(f"{API}/{copy.id}", headers=auth_headers)).json()
    assert (mine["name"], mine["note"]) == (built_in["name"], built_in["note"])
    assert _what(mine["entries"]) == _what(built_in["entries"])


async def test_starting_a_workout_on_the_pages(client, auth_headers):
    await signup_session(client)
    made = await _add(client, auth_headers, name="Arms", entries=[{"exercise_id": CURL}])
    page = (await client.get(f"/workouts/new?routine_id={made['id']}")).text
    form = _Form(page).data
    assert form["routine_id"] == [made["id"]] and "Yours" in page and "Built in" in page
    # An error keeps what was picked.
    r = await client.post("/workouts", data={**form, "done_on": "2999-01-01"})
    assert r.status_code == 400 and _Form(r.text).data["routine_id"] == [made["id"]]
    r = await client.post("/workouts", data=form)
    assert "workout_from_routine" in r.headers["location"]
    with sync_session() as s:
        assert s.exec(select(Workout)).one().name == "Arms"
    assert "Barbell Curl" in (await client.get(r.headers["location"])).text
    # One that's gone, or no id at all.
    await client.delete(f"{API}/{made['id']}", headers=auth_headers)
    again = _Form((await client.get(f"/workouts/new?routine_id={made['id']}")).text).data
    assert again["routine_id"] == [""]
    for routine_id in (made["id"], "nonsense"):
        r = await client.post("/workouts", data={**again, "routine_id": routine_id})
        assert r.status_code == 400 and "outine" in r.text


async def test_a_workout_for_an_activity_from_a_routine(linked):
    headers = await _headers(linked)
    r = await linked.get("/api/v1/activities", headers=headers)
    activity = r.json()["items"][0]["id"]
    form = _Form((await linked.get(f"/workouts/new?activity_id={activity}")).text).data
    r = await linked.post("/workouts", data={**form, "routine_id": str(PUSH)})
    assert r.status_code == 303
    with sync_session() as s:
        assert str(s.exec(select(Workout)).one().activity_id) == activity
