"""Workouts logged by hand: through the API and the pages, attached to an activity or not, and
that they stay their owner's and outlive the activity."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlmodel import col, delete, select

from app.core.db import get_async_engine, sync_session
from app.models import Exercise, StravaAccount, StravaActivity, User, Workout, WorkoutEntry
from app.models.exercise import ExerciseKind
from app.services import locks, strava, workouts
from app.services.exercise_library import item_id
from app.web import charts
from app.web.session import CSRF_FIELD
from tests.fakes import FakeStrava, make_activity
from tests.test_exercises import _Form
from tests.test_password_change import _lock_waits
from tests.test_web import csrf, link_strava, other_client, signup

API = "/api/v1/workouts"
CURL = str(item_id(ExerciseKind.exercise, "Barbell_Curl"))
DOG = "60deadef-3117-5ed3-9bc6-cb6c0686de05"  # Downward-Facing Dog Pose
PASSWORD = "hunter2hunter2"
SET = {"reps": 5, "weight_kg": 100.0}


def _count(table) -> int:
    with sync_session() as s:
        return len(s.exec(select(table)).all())


@pytest.fixture
async def linked(client, monkeypatch):
    """Logged in (cookies and an API token), with two activities from Strava."""
    fake = FakeStrava(activities=[make_activity(1, days_ago=2), make_activity(2, days_ago=1)])
    monkeypatch.setattr(strava, "new_client", fake)
    await signup(client)
    await link_strava(client)
    return client


async def _headers(client, email: str = "runner@example.com") -> dict[str, str]:
    r = await client.post("/api/v1/auth/login", data={"username": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _activity(strava_id: int = 1) -> StravaActivity:
    with sync_session() as s:
        return s.exec(select(StravaActivity).where(StravaActivity.strava_id == strava_id)).one()


async def _log(client, headers, **body) -> dict:
    r = await client.post(API, headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


# --- The API ------------------------------------------------------------------------------


async def test_it_needs_a_login(client):
    assert (await client.get(API)).status_code == 401


async def test_logging_reading_changing_and_deleting(client, auth_headers):
    made = await _log(
        client,
        auth_headers,
        name="  Push   day ",
        done_on="2026-12-01",
        note="felt\r\nstrong",
        entries=[
            {"exercise_id": CURL, "sets": [SET, {"reps": 12}], "note": " slow "},
            {"exercise_id": DOG, "sets": [{"duration_s": 60}]},
            {"exercise_id": CURL},
        ],
    )
    assert (made["name"], made["note"], made["done_on"]) == (
        "Push day",
        "felt\nstrong",
        "2026-12-01",
    )
    first, pose, last = made["entries"]
    assert (first["name"], first["kind"], first["note"]) == ("Barbell Curl", "exercise", "slow")
    assert first["sets"] == [
        {"reps": 5, "weight_kg": 100.0, "duration_s": None},
        {"reps": 12, "weight_kg": None, "duration_s": None},
    ]
    assert pose["kind"] == "pose" and "CC BY-SA" in pose["attribution"]
    assert last["sets"] == [] and first["attribution"] is None
    url = f"{API}/{made['id']}"
    assert (await client.get(url, headers=auth_headers)).json() == made

    # Only what's given changes; the entries only whole.
    r = await client.patch(url, headers=auth_headers, json={"note": None})
    changed = r.json()
    assert changed["updated_at"] > made["updated_at"]
    assert changed == {**made, "note": None, "updated_at": changed["updated_at"]}
    r = await client.patch(
        url, headers=auth_headers, json={"entries": [{"exercise_id": DOG}, {"exercise_id": CURL}]}
    )
    assert [e["exercise_id"] for e in r.json()["entries"]] == [DOG, CURL]
    assert r.json()["updated_at"] > changed["updated_at"]
    assert _count(WorkoutEntry) == 2
    r = await client.patch(url, headers=auth_headers, json={"entries": []})
    assert r.json()["entries"] == [] and r.json()["name"] == "Push day"

    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    for r in (
        await client.get(url, headers=auth_headers),
        await client.patch(url, headers=auth_headers, json={"name": "x"}),
        await client.delete(url, headers=auth_headers),
    ):
        assert r.status_code == 404


@pytest.mark.parametrize(
    "bad",
    [
        {"done_on": "2999-01-01"},
        {"done_on": "soon"},
        {"name": "x" * 101},
        {"note": "x" * 2001},
        {"activity_id": str(uuid.uuid4())},
        {"entries": [{"exercise_id": str(uuid.uuid4())}]},
        {"entries": [{"exercise_id": CURL}] * 101},
        {"entries": [{"exercise_id": CURL, "sets": [{"reps": 1}] * 101}]},
        {"entries": [{"exercise_id": CURL, "note": "x" * 501}]},
        *(
            {"entries": [{"exercise_id": CURL, "sets": [one]}]}
            for one in (
                {},
                {"weight_kg": 20},
                {"reps": 0},
                {"reps": True},
                {"reps": 10_001},
                {"reps": 2.5},
                {"reps": 1, "weight_kg": -1},
                {"reps": 1, "weight_kg": 1000.5},
                {"reps": 1, "weight_kg": True},
                {"duration_s": 0},
                {"duration_s": 86_401},
            )
        ),
    ],
)
async def test_what_cant_be_saved(client, auth_headers, bad):
    assert (await client.post(API, headers=auth_headers, json=bad)).status_code == 422
    made = await _log(client, auth_headers, name="As it was", entries=[{"exercise_id": CURL}])
    url = f"{API}/{made['id']}"
    assert (await client.patch(url, headers=auth_headers, json=bad)).status_code == 422
    assert (await client.get(url, headers=auth_headers)).json() == made


async def test_the_limits_themselves_are_fine(client, auth_headers):
    most = {"reps": 10_000, "weight_kg": 1000, "duration_s": 86_400}
    entry = {"exercise_id": CURL, "sets": [most] * 100, "note": "x" * 500}
    made = await _log(client, auth_headers, name="x" * 100, note="x" * 2000, entries=[entry] * 100)
    assert len(made["entries"]) == 100 and len(made["entries"][99]["sets"]) == 100


@pytest.mark.parametrize("field", ["done_on", "entries"])
async def test_null_isnt_left_out(client, auth_headers, field):
    made = await _log(client, auth_headers)
    r = await client.patch(f"{API}/{made['id']}", headers=auth_headers, json={field: None})
    assert r.status_code == 422


async def test_today_is_the_users(client, auth_headers, clock):
    clock(datetime(2026, 12, 7, 23, 30, tzinfo=UTC))  # the 8th in Tokyo
    await client.patch(
        "/api/v1/users/me/preferences", headers=auth_headers, json={"time_zone": "Asia/Tokyo"}
    )
    assert (await _log(client, auth_headers))["done_on"] == "2026-12-08"
    r = await client.post(API, headers=auth_headers, json={"done_on": "2026-12-09"})
    assert r.status_code == 422


async def test_listing(client, auth_headers):
    for day in ("2026-12-01", "2026-12-03", "2026-12-02"):
        await _log(client, auth_headers, done_on=day, name=day, entries=[{"exercise_id": CURL}])
    await _log(client, auth_headers, done_on="2026-12-03", name="later", entries=[])

    async def names(**params) -> list[str]:
        r = await client.get(API, headers=auth_headers, params=params)
        assert r.status_code == 200, r.text
        return [w["name"] for w in r.json()["items"]]

    assert await names() == ["later", "2026-12-03", "2026-12-02", "2026-12-01"]
    assert await names(first="2026-12-02", last="2026-12-02") == ["2026-12-02"]
    assert await names(exercise_id=CURL, limit=1, offset=1) == ["2026-12-02"]
    assert await names(exercise_id=DOG) == []
    r = await client.get(API, headers=auth_headers, params={"offset": 50})
    assert r.json() == {"total": 4, "items": [], "next_cursor": None}
    for bad in ({"limit": 101}, {"offset": -1}, {"first": "x"}, {"exercise_id": "x"}):
        assert (await client.get(API, headers=auth_headers, params=bad)).status_code == 422


async def test_an_exercise_changed_or_deleted_since(client, auth_headers):
    """Its name now, while it's there; the one it had, after. The entry stays either way, also
    when the rest of the workout is changed."""
    new = {"name": "Sled push"}
    mine = (await client.post("/api/v1/exercises", headers=auth_headers, json=new)).json()
    made = await _log(client, auth_headers, entries=[{"exercise_id": mine["id"], "sets": [SET]}])
    url, theirs = f"{API}/{made['id']}", f"/api/v1/exercises/{mine['id']}"
    await client.patch(theirs, headers=auth_headers, json={"name": "Prowler"})
    entry = (await client.get(url, headers=auth_headers)).json()["entries"][0]
    assert (entry["name"], entry["exercise_deleted"]) == ("Prowler", False)
    await client.delete(theirs, headers=auth_headers)
    entry = (await client.get(url, headers=auth_headers)).json()["entries"][0]
    assert (entry["name"], entry["exercise_deleted"]) == ("Sled push", True)
    again = {"exercise_id": mine["id"], "sets": [{"reps": 8}]}
    r = await client.patch(
        url, headers=auth_headers, json={"entries": [again, {"exercise_id": CURL}]}
    )
    assert r.status_code == 200, r.text
    assert [e["name"] for e in r.json()["entries"]] == ["Sled push", "Barbell Curl"]
    # But it can't go in another one.
    r = await client.post(API, headers=auth_headers, json={"entries": [again]})
    assert r.status_code == 422


# --- Sent again, and at once --------------------------------------------------------------


async def test_a_deleted_exercise_keeps_each_name_it_was_logged_with(client, auth_headers):
    mine = (
        await client.post("/api/v1/exercises", headers=auth_headers, json={"name": "Sled"})
    ).json()["id"]
    made = await _log(client, auth_headers, entries=[{"exercise_id": mine, "sets": [SET]}])
    exercise_url, url = f"/api/v1/exercises/{mine}", f"{API}/{made['id']}"
    await client.patch(exercise_url, headers=auth_headers, json={"name": "Prowler"})
    await signup_session(client)
    await _entry(client, f"/workouts/{made['id']}", mine)
    assert (await client.delete(exercise_url, headers=auth_headers)).status_code == 204

    async def names_after(entries: list[dict]) -> list[str]:
        sent = [{k: e[k] for k in ("exercise_id", "sets", "note")} for e in entries]
        r = await client.patch(url, headers=auth_headers, json={"entries": sent})
        return [e["name"] for e in r.json()["entries"]]

    entries = (await client.get(url, headers=auth_headers)).json()["entries"]
    assert [e["name"] for e in entries] == ["Sled", "Prowler"]
    assert await names_after(entries) == ["Sled", "Prowler"]
    changed = [entries[0] | {"note": "heavy"}, entries[1]]
    assert await names_after(changed) == ["Sled", "Prowler"]
    assert await names_after(changed[::-1]) == ["Prowler", "Sled"]
    # One edited and moved in one go: the other, as it was, keeps its name.
    entries = (await client.get(url, headers=auth_headers)).json()["entries"]
    assert [e["name"] for e in entries] == ["Prowler", "Sled"]
    moved = [entries[1] | {"note": "light"}, entries[0]]
    assert await names_after(moved) == ["Sled", "Prowler"]
    # Two that are otherwise the same: the one that's still where it was is the unchanged one.
    alike = [entries[1] | {"note": "same"}, entries[0] | {"note": "same"}]
    assert await names_after(alike) == ["Sled", "Prowler"]
    alike = [entry | {"sets": [SET]} for entry in alike]
    assert await names_after(alike) == ["Sled", "Prowler"]
    assert await names_after([alike[0] | {"note": "first"}, alike[1]]) == ["Sled", "Prowler"]
    assert await names_after(alike) == ["Sled", "Prowler"]
    assert await names_after([alike[0], alike[1] | {"note": "last"}]) == ["Sled", "Prowler"]
    entries = [alike[0], alike[1] | {"note": "last"}]
    assert await names_after([entries[1]]) == ["Prowler"]  # without the other
    assert await names_after([entries[1]] * 2) == ["Prowler", "Prowler"]


async def test_sending_entries_again_after_a_rename_keeps_the_logged_name(client, auth_headers):
    mine = (
        await client.post("/api/v1/exercises", headers=auth_headers, json={"name": "Sled"})
    ).json()["id"]
    first, more = {"exercise_id": mine, "sets": [SET]}, {"exercise_id": mine, "note": "more"}
    exercise_url = f"/api/v1/exercises/{mine}"
    urls = [f"{API}/{(await _log(client, auth_headers, entries=[first]))['id']}" for _ in range(4)]
    await client.patch(exercise_url, headers=auth_headers, json={"name": "Prowler"})
    again = ([first], [first, {"exercise_id": DOG}], [first | {"note": "heavy"}], [first, more])
    for url, entries in zip(urls, again, strict=True):
        r = await client.patch(url, headers=auth_headers, json={"entries": entries})
        assert r.json()["entries"][0]["name"] == "Prowler"  # as it is now
    assert (await client.delete(exercise_url, headers=auth_headers)).status_code == 204
    names = [
        [e["name"] for e in (await client.get(url, headers=auth_headers)).json()["entries"]]
        for url in urls
    ]
    assert names == [["Sled"], ["Sled", "Downward-Facing Dog Pose"], ["Sled"], ["Sled", "Prowler"]]


async def test_moving_then_changing_one_at_a_time_keeps_the_names(client, auth_headers):
    """What docs/workouts.md says to do, with an edit that looks like the other entry did."""
    mine = (
        await client.post("/api/v1/exercises", headers=auth_headers, json={"name": "Sled"})
    ).json()["id"]
    five, ten, eight = ({"exercise_id": mine, "sets": [{"reps": n}]} for n in (5, 10, 8))
    exercise_url = f"/api/v1/exercises/{mine}"
    url = f"{API}/{(await _log(client, auth_headers, entries=[five]))['id']}"
    await client.patch(exercise_url, headers=auth_headers, json={"name": "Prowler"})
    await client.patch(url, headers=auth_headers, json={"entries": [five, ten]})
    await client.delete(exercise_url, headers=auth_headers)
    for entries in ([ten, five], [five, five], [five, eight]):
        r = await client.patch(url, headers=auth_headers, json={"entries": entries})
        assert [e["name"] for e in r.json()["entries"]] == ["Prowler", "Sled"], entries


async def test_one_sent_again_is_the_same_one(client, auth_headers, monkeypatch):
    body = {"client_id": "phone-1", "name": "Once", "entries": [{"exercise_id": CURL}]}
    made = await _log(client, auth_headers, **body)
    monkeypatch.setattr(workouts, "MAX_PER_USER", 1)
    # Whatever the rest says, also at the limit.
    r = await client.post(API, headers=auth_headers, json={**body, "done_on": "2999-01-01"})
    assert (r.status_code, r.json()) == (200, made)
    r = await client.post(API, headers=auth_headers, json={"client_id": "phone-2"})
    assert r.status_code == 422 and "1 workouts" in r.json()["detail"]


async def test_two_copies_at_once_store_one(client, auth_headers):
    body = {"client_id": "phone-1", "entries": [{"exercise_id": CURL}]}
    results = await asyncio.gather(
        *(client.post(API, headers=auth_headers, json=body) for _ in range(4))
    )
    assert sorted(r.status_code for r in results) == [200, 200, 200, 201]
    assert len({r.json()["id"] for r in results}) == 1
    assert (_count(Workout), _count(WorkoutEntry)) == (1, 1)


async def test_different_ones_at_once_stay_within_the_limit(client, auth_headers, monkeypatch):
    monkeypatch.setattr(workouts, "MAX_PER_USER", 2)
    results = await asyncio.gather(
        *(client.post(API, headers=auth_headers, json={"name": str(n)}) for n in range(5))
    )
    assert sorted(r.status_code for r in results) == [201, 201, 422, 422, 422]


async def test_two_changes_at_once_dont_mix_their_entries(client, auth_headers):
    made = await _log(client, auth_headers, entries=[{"exercise_id": CURL}])
    results = await asyncio.gather(
        *(
            client.patch(
                f"{API}/{made['id']}",
                headers=auth_headers,
                json={"entries": [{"exercise_id": i}] * n},
            )
            for i, n in ((CURL, 2), (DOG, 3))
        )
    )
    assert [r.status_code for r in results] == [200, 200]
    assert [len(r.json()["entries"]) for r in results] == [2, 3]
    assert _count(WorkoutEntry) in (2, 3)


async def test_client_ids_are_each_users_own(client, app, auth_headers):
    await _log(client, auth_headers, client_id="same")
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        theirs = await _headers(other, "other@example.com")
        await _log(other, theirs, client_id="same")
    assert _count(Workout) == 2


# --- Attached to an activity --------------------------------------------------------------


async def test_one_for_an_activity(linked):
    headers = await _headers(linked)
    activity = _activity()
    made = await _log(linked, headers, activity_id=str(activity.id))
    assert activity.start_date is not None
    assert made["done_on"] == activity.start_date.date().isoformat()  # its day, not today
    r = await linked.get(API, headers=headers, params={"activity_id": str(activity.id)})
    assert [w["id"] for w in r.json()["items"]] == [made["id"]]
    # It has one now. Another can't take its place, but the same one can say so again.
    r = await linked.post(API, headers=headers, json={"activity_id": str(activity.id)})
    assert r.status_code == 422 and "already" in r.json()["detail"]
    url = f"{API}/{made['id']}"
    r = await linked.patch(url, headers=headers, json={"activity_id": str(activity.id)})
    assert r.status_code == 200
    r = await linked.patch(url, headers=headers, json={"activity_id": None})
    assert r.json()["activity_id"] is None and r.json()["done_on"] == made["done_on"]
    other = await _log(linked, headers, activity_id=str(activity.id))
    r = await linked.patch(url, headers=headers, json={"activity_id": str(activity.id)})
    assert r.status_code == 422
    assert (await linked.delete(f"{API}/{other['id']}", headers=headers)).status_code == 204
    assert _count(StravaActivity) == 2  # the activity stays


async def test_two_for_one_activity_at_once(linked):
    headers = await _headers(linked)
    body = {"activity_id": str(_activity().id)}
    results = await asyncio.gather(
        *(linked.post(API, headers=headers, json=body) for _ in range(3))
    )
    assert sorted(r.status_code for r in results) == [201, 422, 422]


async def test_it_outlives_its_activity(linked):
    headers = await _headers(linked)
    made = await _log(
        linked, headers, activity_id=str(_activity().id), entries=[{"exercise_id": CURL}]
    )
    with sync_session() as s:
        s.exec(delete(StravaActivity).where(col(StravaActivity.strava_id) == 1))
        s.commit()
    after = (await linked.get(f"{API}/{made['id']}", headers=headers)).json()
    # Changed, for GET /changes, only in that.
    assert after == {**made, "activity_id": None, "updated_at": after["updated_at"]}
    assert after["updated_at"] > made["updated_at"]


async def test_its_activity_deleted_during_a_change(linked, monkeypatch):
    """That doesn't wait for the user's row, so the answer is read again once it's stored."""
    headers = await _headers(linked)
    made = await _log(linked, headers, activity_id=str(_activity().id))
    read = workouts._row

    async def then_deleted(*args):
        row = await read(*args)
        with sync_session() as s:
            s.exec(delete(StravaActivity))
            s.commit()
        return row

    monkeypatch.setattr(workouts, "_row", then_deleted)
    r = await linked.patch(f"{API}/{made['id']}", headers=headers, json={"name": "Changed"})
    assert r.status_code == 200 and r.json()["activity_id"] is None
    assert r.json() == (await linked.get(f"{API}/{made['id']}", headers=headers)).json()


async def test_the_account_deleted_while_one_is_logged(client, auth_headers):
    with sync_session() as deleting:
        deleting.exec(delete(User))
        logging = asyncio.create_task(client.post(API, headers=auth_headers, json={}))
        while not await _lock_waits():
            assert not logging.done()
            await asyncio.sleep(0.01)
        deleting.commit()
    r = await logging
    assert r.status_code == 401 and r.json() == {"detail": "This account was deleted."}
    assert r.headers["www-authenticate"] == "Bearer"


async def test_it_outlives_the_link_to_strava(linked):
    """Unlinking deletes everything of Strava's; what the user typed is theirs."""
    headers = await _headers(linked)
    made = await _log(linked, headers, activity_id=str(_activity().id), name="Mine")
    with sync_session() as s:
        strava.unlink_and_forget(s, s.exec(select(StravaAccount)).one())
        s.commit()
    assert _count(StravaActivity) == 0
    after = (await linked.get(f"{API}/{made['id']}", headers=headers)).json()
    assert (after["name"], after["activity_id"]) == ("Mine", None)


async def test_unlinking_and_changing_a_workout_never_wait_for_each_other(linked):
    """Unlinking takes the user's row before their activities, as changing a workout does."""
    made = await _log(linked, await _headers(linked), activity_id=str(_activity().id))

    def unlink() -> None:
        with sync_session() as s:
            strava.unlink_and_forget(s, s.exec(select(StravaAccount)).one())

    with sync_session() as change:
        user_id = change.exec(select(User.id)).one()
        change.exec(locks.user_row(user_id))
        unlinking = asyncio.create_task(asyncio.to_thread(unlink))
        while not await _lock_waits():
            assert not unlinking.done()
            await asyncio.sleep(0.01)
        # It waits for us, holding nothing we go on to take.
        workout = change.exec(select(Workout).with_for_update(nowait=True)).one()
        change.exec(select(StravaActivity).with_for_update(nowait=True)).all()
        workout.name = "Changed"
        change.add(workout)
        change.commit()
    await unlinking
    after = (await linked.get(f"/workouts/{made['id']}")).text
    assert "Changed" in after and _count(StravaActivity) == 0


async def test_they_are_each_users_own(linked, app):
    headers = await _headers(linked)
    mine = await _log(linked, headers, entries=[{"exercise_id": CURL}])
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        theirs = await _headers(other, "other@example.com")
        url, page = f"{API}/{mine['id']}", f"/workouts/{mine['id']}"
        assert (await other.get(API, headers=theirs)).json()["total"] == 0
        for r in (
            await other.get(url, headers=theirs),
            await other.patch(url, headers=theirs, json={"name": "x"}),
            await other.delete(url, headers=theirs),
            await other.get(page),
            await other.get(f"{page}/add"),
        ):
            assert r.status_code == 404
        # Nor can one be attached to somebody else's activity.
        r = await other.post(API, headers=theirs, json={"activity_id": str(_activity().id)})
        assert r.status_code == 422
        assert (await other.get(f"/workouts/new?activity_id={_activity().id}")).status_code == 404
        token = {CSRF_FIELD: csrf(other)}
        entry = f"{page}/entries/{mine['entries'][0]['id']}"
        new = {"exercise_id": CURL, "entry_id": str(uuid.uuid4())}
        for path, data in (
            (page, {"done_on": "2026-12-01"}),
            (f"{page}/delete", {}),
            (f"{page}/entries", new),
            (entry, {"reps": "1"}),
            (f"{entry}/up", {}),
            (f"{entry}/delete", {}),
        ):
            assert (await other.post(path, data=token | data)).status_code == 404, path
    assert (await linked.get(f"{API}/{mine['id']}", headers=headers)).json() == mine


# --- The pages ----------------------------------------------------------------------------


def _where(response) -> str:
    assert response.status_code == 303, response.text
    return response.headers["location"].split("?")[0].split("#")[0]


async def _entry(client, url: str, exercise: str = CURL) -> str:
    entry_id = str(uuid.uuid4())
    data = {CSRF_FIELD: csrf(client), "exercise_id": exercise, "entry_id": entry_id}
    for _ in range(2):  # a double click adds one
        r = await client.post(f"{url}/entries", data=data)
        assert _where(r) == url and r.headers["location"].endswith(f"#entry-{entry_id}")
    return entry_id


async def test_logging_one_on_the_pages(linked):
    activity = _activity()
    page = (await linked.get(f"/activities/{activity.id}")).text
    new = f"/workouts/new?activity_id={activity.id}"
    assert new in page
    form = _Form((await linked.get(new)).text).data
    assert activity.start_date is not None
    assert form["done_on"] == [activity.start_date.date().isoformat()]
    r = await linked.post("/workouts", data=form | {"name": "Push <day>"})
    url = _where(r)
    assert _where(await linked.post("/workouts", data=form)) == url  # a double click
    assert _where(await linked.get(new)) == url  # it has one: that's the one to change
    page = (await linked.get(url)).text
    assert "Push &lt;day&gt;" in page and "Nothing in it yet" in page

    found = (await linked.get(f"{url}/add?q=barbell+curl")).text
    assert "Barbell Curl" in found and 'value="barbell curl"' in found
    entry = await _entry(linked, url)
    await _entry(linked, url, DOG)
    r = await linked.post(
        f"{url}/entries/{entry}",
        data={
            CSRF_FIELD: csrf(linked),
            "reps": ["5", "", "12", ""],
            "weight": ["62.5", "", "", ""],
            "duration_s": ["", "", "", "90"],
            "note": "slow",
        },
    )
    assert _where(r) == url
    page = (await linked.get(url)).text
    assert "5 \u00d7 62.5 kg · 12 · 1:30" in page and "Open Yoga Poses" in page
    for path in (f"/activities/{activity.id}", f"/exercises/{CURL}"):
        assert "5 \u00d7 62.5 kg · 12 · 1:30" in (await linked.get(path)).text
    page = (await linked.get("/workouts")).text
    assert "Barbell Curl" in page and "(3 sets)" in page and "1 workout<" in page
    assert "Push &lt;day&gt;" in (await linked.get(f"/workouts?exercise={CURL}")).text


@pytest.mark.parametrize("units", ["metric", "imperial"])
async def test_saving_the_forms_unchanged_changes_nothing(client, auth_headers, units):
    """Weights are shown rounded, and in pounds for some: sent back as shown, they stay."""
    prefs = {"units": units}
    await client.patch("/api/v1/users/me/preferences", headers=auth_headers, json=prefs)
    made = await _log(
        client,
        auth_headers,
        name="Push day",
        note="one\ntwo",
        entries=[
            {
                "exercise_id": CURL,
                "note": "slow\nelbows in",
                "sets": [
                    {"reps": 5, "weight_kg": 61.23496995},
                    {"reps": 3, "weight_kg": 33.333333, "duration_s": 20},
                    {"reps": 9},
                    {"duration_s": 45},
                    {"reps": 1, "weight_kg": 0},
                ],
            }
        ],
    )
    await signup_session(client)
    url = f"/workouts/{made['id']}"
    page = (await client.get(url)).text
    entry_form, details_form = page.split('class="stack">')[1:3]
    entry = made["entries"][0]["id"]
    sent = _Form('class="stack">' + entry_form).data
    assert sent["weight"][0] == ("135" if units == "imperial" else "61.23")
    assert _where(await client.post(f"{url}/entries/{entry}", data=sent)) == url
    sent = _Form('class="stack">' + details_form).data
    assert _where(await client.post(url, data=sent)) == url
    after = (await client.get(f"{API}/{made['id']}", headers=auth_headers)).json()
    assert after == {**made, "updated_at": after["updated_at"]}


@pytest.mark.parametrize(("shown", "now"), [("imperial", "metric"), ("metric", "imperial")])
async def test_units_changed_while_the_sets_form_was_open(client, auth_headers, shown, now):
    """Its weights are in the unit it showed, whatever the user's is by the time it's sent."""

    async def use(units: str) -> None:
        url = "/api/v1/users/me/preferences"
        r = await client.patch(url, headers=auth_headers, json={"units": units})
        assert r.status_code == 200

    await use(shown)
    sets = [{"reps": 5, "weight_kg": 61.23496995}]
    made = await _log(client, auth_headers, entries=[{"exercise_id": CURL, "sets": sets}])
    await signup_session(client)
    url = f"/workouts/{made['id']}"
    form = _Form((await client.get(url)).text).data
    await use(now)
    entry_url = f"{url}/entries/{made['entries'][0]['id']}"
    # An error shows what was typed in the unit it was typed in, and sends that again.
    r = await client.post(entry_url, data=form | {"reps": ["0"]})
    unit = "lb" if shown == "imperial" else "kg"
    assert r.status_code == 400 and f"Weight ({unit})" in r.text
    again = _Form(r.text).data
    assert again["units"] == [shown] and again["weight"][0] == form["weight"][0]
    _where(await client.post(entry_url, data=again | {"reps": ["5"]}))
    after = (await client.get(f"{API}/{made['id']}", headers=auth_headers)).json()
    assert after["entries"][0]["sets"] == made["entries"][0]["sets"]


async def signup_session(client) -> None:
    """Log in with cookies as the user `auth_headers` made."""
    await client.get("/login")
    r = await client.post(
        "/login",
        data={"email": "runner@example.com", "password": PASSWORD, CSRF_FIELD: csrf(client)},
    )
    assert r.status_code == 303, r.text


async def test_an_error_keeps_what_was_typed(client):
    await signup(client)
    token = {CSRF_FIELD: csrf(client)}
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    r = await client.post("/workouts", data=token | {"name": "Kept", "done_on": tomorrow})
    assert r.status_code == 400 and 'value="Kept"' in r.text and "after today" in r.text
    assert _count(Workout) == 0
    url = _where(await client.post("/workouts", data=token | {"done_on": "2026-12-01"}))
    for day in (tomorrow, "", "soon"):
        r = await client.post(url, data=token | {"name": "Kept", "done_on": day})
        assert r.status_code == 400 and 'value="Kept"' in r.text, day
    entry = await _entry(client, url)
    for bad, message in (
        ({"reps": ["5", "0"], "weight": ["77", ""]}, "Set 2: reps:"),
        ({"reps": ["5"], "weight": ["heavy"]}, "Set 1: the weight isn&#39;t a number"),
        ({"reps": ["5"], "weight": ["nan"]}, "Set 1: the weight is from 0 to 1000 kg"),
        ({"reps": ["5"], "weight": ["1e999"]}, "Set 1: the weight is from 0 to 1000 kg"),
        ({"reps": [""], "weight": ["77"]}, "Set 1: A set needs its reps"),
        ({"reps": ["5"], "note": "x" * 501}, "Note:"),
        ({"reps": ["5"] * 101}, "Sets:"),
    ):
        r = await client.post(f"{url}/entries/{entry}", data=token | bad)
        assert r.status_code == 400 and message in r.text, (bad, r.status_code)
        assert f'value="{(bad.get("weight") or bad["reps"])[0]}"' in r.text
    with sync_session() as s:
        assert s.exec(select(WorkoutEntry)).one().sets == []


async def test_an_activity_that_went_or_was_logged_meanwhile_keeps_what_was_typed(linked):
    for strava_id, message in ((1, "isn&#39;t here any more"), (2, "has a workout already")):
        activity = _activity(strava_id)
        page = (await linked.get(f"/workouts/new?activity_id={activity.id}")).text
        form = _Form(page).data | {"name": "Kept", "note": "all of it"}
        if strava_id == 1:
            with sync_session() as s:
                s.exec(delete(StravaActivity).where(col(StravaActivity.id) == activity.id))
                s.commit()
        else:
            await _log(linked, await _headers(linked), activity_id=str(activity.id))
        before = _count(Workout)
        r = await linked.post("/workouts", data=form)
        assert r.status_code == 400 and message in r.text
        assert 'value="Kept"' in r.text and "all of it" in r.text and _count(Workout) == before
        # Without its activity it can be sent again; with one that's logged, there's a link.
        if strava_id == 1:
            _where(await linked.post("/workouts", data=_Form(r.text).data))
            assert _count(Workout) == before + 1
        else:
            assert ">Open it</a>" in r.text


async def test_moving_and_removing_entries(client):
    await signup(client)
    token = {CSRF_FIELD: csrf(client)}
    url = _where(await client.post("/workouts", data=token | {"done_on": "2026-12-01"}))
    first, second = await _entry(client, url), await _entry(client, url, DOG)

    def order() -> list[str]:
        with sync_session() as s:
            rows = s.exec(select(WorkoutEntry).order_by(col(WorkoutEntry.position)))
            return [str(row.id) for row in rows]

    for _ in range(2):  # the first can't go higher
        assert _where(await client.post(f"{url}/entries/{second}/up", data=token)) == url
        assert order() == [second, first]
    assert _where(await client.post(f"{url}/entries/{second}/delete", data=token)) == url
    # Gone (another tab): said so, not an error page.
    for path in ("", "/up", "/delete"):
        r = await client.post(f"{url}/entries/{second}{path}", data=token | {"reps": "1"})
        assert "workout_entry_gone" in r.headers["location"]
    third = await _entry(client, url, DOG)
    assert order() == [first, third]
    r = await client.post(
        f"{url}/entries", data=token | {"exercise_id": uuid.uuid4(), "entry_id": uuid.uuid4()}
    )
    assert "workout_entry_refused" in r.headers["location"]
    r = await client.post(f"{url}/delete", data=token)
    assert _where(r) == "/workouts" and _count(WorkoutEntry) == 0


async def test_two_clicks_at_once_on_different_exercises_add_both(client):
    await signup(client)
    token = {CSRF_FIELD: csrf(client)}
    url = _where(await client.post("/workouts", data=token | {"done_on": "2026-12-01"}))
    await asyncio.gather(*(_entry(client, url, i) for i in (CURL, DOG, CURL)))
    with sync_session() as s:
        assert sorted(s.exec(select(WorkoutEntry.position))) == [0, 1, 2]


async def test_pages_of_workouts(client, auth_headers):
    await signup_session(client)
    assert "No workouts yet" in (await client.get("/workouts?page=3")).text
    with sync_session() as s:
        user_id = s.exec(select(User.id)).one()
        s.add_all(Workout(user_id=user_id, done_on=date(2026, 12, 1)) for _ in range(40))
        s.commit()
    page = (await client.get("/workouts?page=99")).text
    assert "Page 2 of 2" in page and 'href="/workouts?page=1"' in page
    assert "Page 3" not in page and "No workouts" not in page
    # An exercise that isn't one is no filter.
    for odd in ("x", str(uuid.uuid4())):
        assert "40 workouts" in (await client.get(f"/workouts?exercise={odd}")).text
    assert "No workouts with it" in (await client.get(f"/workouts?exercise={CURL}")).text
    # A pose's name is credited even with nothing under it.
    page = (await client.get(f"/workouts?exercise={DOG}")).text
    assert "No workouts with it" in page and "Open Yoga Poses" in page


async def test_a_page_past_the_end(client, auth_headers):
    for day in range(1, 6):
        await _log(client, auth_headers, done_on=f"2026-12-0{day}")

    async def days(limit: int, offset: int) -> list[int]:
        r = await client.get(f"{API}?limit={limit}&offset={offset}", headers=auth_headers)
        assert r.status_code == 200 and r.json()["total"] == 5
        return [int(w["done_on"][-2:]) for w in r.json()["items"]]

    assert await days(2, 0) == [5, 4] and await days(2, 4) == [1]
    assert await days(3, 4) == [1]  # not a whole number of pages in
    for past in (5, 6, 10_001, 10**12):
        assert await days(2, past) == [], past


async def test_one_deleted_while_the_last_page_is_read(client, auth_headers):
    """The count and the page come from one read, so the page is never empty."""
    await signup_session(client)
    with sync_session() as s:
        user_id = s.exec(select(User.id)).one()
        s.add_all(Workout(user_id=user_id, done_on=date(2026, 12, d)) for d in range(1, 22))
        s.commit()
    engine, deleted = get_async_engine().sync_engine, []

    def delete_the_oldest(conn, cursor, statement, *args) -> None:
        if "FROM workouts" in statement and not deleted:
            deleted.append(statement)
            with sync_session() as s:
                s.exec(delete(Workout).where(col(Workout.done_on) == date(2026, 12, 1)))
                s.commit()

    event.listen(engine, "after_cursor_execute", delete_the_oldest)
    try:
        page = (await client.get("/workouts?page=99")).text
    finally:
        event.remove(engine, "after_cursor_execute", delete_the_oldest)
    assert deleted and _count(Workout) == 20
    assert "No workouts yet" not in page and "Page 2 of 2" in page


@pytest.mark.no_database
def test_weights_as_shown_and_typed():
    assert [charts.load(x) for x in (None, 0, 100, 62.5, 33.333)] == [
        "",
        "0",
        "100",
        "62.5",
        "33.33",
    ]
    for pounds in range(1, 1000):
        kg = charts.stored_load(pounds, "imperial")
        assert charts.load(kg, "imperial") == str(pounds)


async def test_an_exercise_of_theirs_can_be_logged_and_deleted_at_once(client, auth_headers):
    mine = (
        await client.post("/api/v1/exercises", headers=auth_headers, json={"name": "Sled"})
    ).json()["id"]
    logged, gone = await asyncio.gather(
        client.post(API, headers=auth_headers, json={"entries": [{"exercise_id": mine}]}),
        client.delete(f"/api/v1/exercises/{mine}", headers=auth_headers),
    )
    assert logged.status_code in (201, 422) and gone.status_code == 204
    assert _count(Exercise) == 0
