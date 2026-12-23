"""A name preset's routine: linked in the rotation's rules, offered on the Rotation page, Home and
when logging an activity; and saving a workout as a routine."""

import asyncio
import uuid
from datetime import datetime, time
from html.parser import HTMLParser

import pytest
from sqlmodel import delete, select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import Routine, StravaActivity, User
from app.models.routine import ENTRIES_MAX, SETS_MAX
from app.services import rotation
from tests.test_exercises import _Form
from tests.test_password_change import _lock_waits
from tests.test_rotation import DAYS, TODAY, _add
from tests.test_routines import API as ROUTINES
from tests.test_routines import EXERCISES, PUSH, SETS, _exercise, _post, _stored, _what
from tests.test_routines import _add as _routine
from tests.test_web import other_client, signup
from tests.test_workouts import API as WORKOUTS
from tests.test_workouts import CURL, DOG, _headers, _log, signup_session

RULES = "/api/v1/rotation/rules"
PRESETS = "/api/v1/users/me/name-presets"
LEG = "Leg Day"
BACK = "Back & Bis"
PUSH_ID = str(PUSH)


@pytest.fixture(autouse=True)
def _fixed_day(clock) -> None:
    clock(datetime.combine(TODAY, time(20), get_settings().timezone))


async def _put(client, headers, code: int = 200, **body) -> dict:
    r = await client.put(RULES, headers=headers, json={"days": DAYS, **body})
    assert r.status_code == code, r.text
    return r.json()


async def _rules(client, headers) -> dict:
    return (await client.get(RULES, headers=headers)).json()


async def _presets(client, headers, *names: str) -> None:
    r = await client.put(f"{PRESETS}/Workout", headers=headers, json={"names": names})
    assert r.status_code == 200, r.text


# --- Linking ------------------------------------------------------------------------------


async def test_linking_and_unlinking(client, auth_headers):
    mine = (await _routine(client, auth_headers, name="Legs"))["id"]
    assert (await _rules(client, auth_headers))["routines"] == {}
    # Named as the preset is, in the rotation or not.
    links = {" leg  DAY ": mine, BACK: PUSH_ID, "Post Run Stretch": PUSH_ID}
    saved = (await _put(client, auth_headers, routines=links))["routines"]
    assert saved == {LEG: mine, BACK: PUSH_ID, "Post Run Stretch": PUSH_ID}
    assert (await _rules(client, auth_headers))["routines"] == saved
    # Without them (as the app before it knew of them sends it), or null: they stay.
    for body in ({}, {"routines": None}, {"days": []}):
        assert (await _put(client, auth_headers, **body))["routines"] == saved
    await client.delete(RULES, headers=auth_headers)
    assert (await _rules(client, auth_headers))["routines"] == saved
    for links in ({LEG: mine}, {}):
        assert (await _put(client, auth_headers, routines=links))["routines"] == links
    with sync_session() as s:
        assert s.exec(select(User)).one().preset_routines is None


async def test_what_cant_be_linked(client, app, auth_headers):
    before = await _put(client, auth_headers, routines={LEG: PUSH_ID})
    async with await other_client(app) as other:
        await signup(other, email="other@example.com")
        theirs = await _routine(other, await _headers(other, "other@example.com"))
    for links, detail in (
        ({LEG: str(uuid.uuid4())}, "pick another"),
        ({LEG: theirs["id"]}, "pick another"),
        ({"Nope": PUSH_ID}, "Not one of your name presets"),
        ({"": PUSH_ID}, "Not one of your name presets"),
        ({"a\0b": PUSH_ID}, "Not one of your name presets"),
        ({LEG: "nonsense"}, "uuid"),
        ({LEG: None}, "UUID"),
    ):
        # Nothing of a refused request is kept, its days neither.
        said = str(await _put(client, auth_headers, 422, days=[], routines=links))
        assert detail.lower() in said.lower(), links
    # Nor are routines from one whose days are refused.
    await _put(client, auth_headers, 422, days=[["Nope"], [LEG]], routines={})
    assert await _rules(client, auth_headers) == before


async def test_a_link_follows_the_presets_name(client, auth_headers):
    """Renamed, it's another preset; back again, it has its routine again."""
    days = [["Row"], ["Swim"]]
    await _presets(client, auth_headers, "Row", "Swim", "Lift")
    links = {"Lift": PUSH_ID, "Row": PUSH_ID}
    sent = await _put(client, auth_headers, days=days, routines=links)
    await _presets(client, auth_headers, "Row", "Swim", "Heavy")
    assert (await _rules(client, auth_headers))["routines"] == {"Row": PUSH_ID}
    # Sent as it was before (a phone that was offline), it's not refused.
    assert (await _put(client, auth_headers, **sent))["routines"] == {"Row": PUSH_ID}
    await _put(client, auth_headers, days=days, routines={})
    await _presets(client, auth_headers, "Row", "Swim", "LIFT")
    assert (await _rules(client, auth_headers))["routines"] == {"LIFT": PUSH_ID}


async def test_a_removed_preset_still_in_the_rotation(client, auth_headers):
    """Its workout stays in its day, without its routine until the name is back."""
    await signup_session(client)
    await _presets(client, auth_headers, "Row", "Swim", "Lift")
    days = [["Row"], ["Swim"]]
    links = {"Row": PUSH_ID, "Lift": PUSH_ID}
    await _put(client, auth_headers, days=days, routines=links)
    await _presets(client, auth_headers, "Swim", "Heavy")
    assert (await _rules(client, auth_headers))["routines"] == {}
    today = (await client.get("/api/v1/rotation", headers=auth_headers)).json()["today"]
    assert (today["workouts"], today["routines"]) == (["Row"], [])
    _add(0, "Lift")
    with sync_session() as s:
        activity = s.exec(select(StravaActivity)).one().id
    page = (await client.get(f"/workouts/new?activity_id={activity}")).text
    assert _Form(page).data["routine_id"] == [""]
    other = (await _routine(client, auth_headers))["id"]
    await _put(client, auth_headers, 422, days=days, routines={"Row": other})
    # The page doesn't offer it one, and saving it (or clearing the rest) keeps the link.
    form = _RotationForm((await client.get("/rotation")).text).data
    assert "Routine for Row" not in (await client.get("/rotation")).text
    assert (await client.post("/rotation", data=form)).status_code == 303
    await _put(client, auth_headers, days=days, routines={})
    await _presets(client, auth_headers, "Row", "Swim", "Lift")
    assert (await _rules(client, auth_headers))["routines"] == links


async def test_a_preset_spelled_otherwise_on_the_page(client, auth_headers):
    """It's the same preset: the page has its day and its routine, also after an error."""
    await signup_session(client)
    await _presets(client, auth_headers, "Lift", "Row", "Swim", "Plank")
    days, links = [["Lift", "Row"], ["Swim"]], {"Lift": PUSH_ID, "Plank": PUSH_ID}
    await _put(client, auth_headers, days=days, routines=links)
    old = _RotationForm((await client.get("/rotation")).text).data
    await _presets(client, auth_headers, "LIFT", "Row", "Swim", "PLANK")
    form = _RotationForm((await client.get("/rotation")).text).data
    assert {k: form[k] for k in ("day", "routine")} == {k: old[k] for k in ("day", "routine")}
    r = await client.post("/rotation", data={**old, "day": ["1", "1", "3", ""]})
    again = _RotationForm(r.text).data
    assert r.status_code == 400 and again["routine"] == old["routine"]
    assert again["day"] == ["1", "1", "3", ""]
    assert (await client.post("/rotation", data={**again, "day": old["day"]})).status_code == 303
    now = await _rules(client, auth_headers)
    assert now["routines"] == {"LIFT": PUSH_ID, "PLANK": PUSH_ID}
    assert now["days"] == [["LIFT", "Row"], ["Swim"]]


async def test_a_preset_added_since_the_page_was_opened(client, auth_headers):
    await signup_session(client)
    await _presets(client, auth_headers, "Row", "Swim")
    form = _RotationForm((await client.get("/rotation")).text).data
    await _presets(client, auth_headers, "Row", "Swim", "Lift")
    await _put(client, auth_headers, days=[], routines={"Lift": PUSH_ID, "Row": PUSH_ID})
    assert (await client.post("/rotation", data=form)).status_code == 303
    assert (await _rules(client, auth_headers))["routines"] == {"Lift": PUSH_ID}

    # Nor does an error lose it, once put right on the page that comes back, which has it.
    links = {"Lift": PUSH_ID, "Row": PUSH_ID}
    await _put(client, auth_headers, days=[], routines=links)
    r = await client.post("/rotation", data={**form, "day": ["1", "3"]})
    again = _RotationForm(r.text).data
    assert r.status_code == 400
    assert dict(zip(again["workout"], again["routine"], strict=True)) == {
        "Row": "",  # as it was sent
        "Swim": "",
        "Lift": PUSH_ID,
    }
    again["day"] = ["1", "2", ""]
    assert (await client.post("/rotation", data=again)).status_code == 303
    assert (await _rules(client, auth_headers))["routines"] == {"Lift": PUSH_ID}


@pytest.mark.parametrize("numbers", [["1", "2"], ["1", "3"]])
async def test_a_preset_back_since_the_page_was_opened(client, auth_headers, numbers):
    """The page had no routine to pick for it: that isn't clearing it, also after an error."""
    await signup_session(client)
    await _presets(client, auth_headers, "Lift", "Swim")
    await _put(client, auth_headers, days=[["Lift"], ["Swim"]], routines={"Lift": PUSH_ID})
    await _presets(client, auth_headers, "Swim")
    form = _RotationForm((await client.get("/rotation")).text).data
    await _presets(client, auth_headers, "Lift", "Swim")
    days = dict(zip(["Lift", "Swim"], numbers, strict=True))
    r = await client.post("/rotation", data={**form, "day": [days[w] for w in form["workout"]]})
    if r.status_code == 400:
        again = _RotationForm(r.text).data
        r = await client.post("/rotation", data={**again, "day": ["1", "2"]})
    assert r.status_code == 303
    assert (await _rules(client, auth_headers))["routines"] == {"Lift": PUSH_ID}


async def test_a_routine_changed_while_an_older_page_is_saved(client, auth_headers):
    """The page didn't have that preset, so what it's changed to meanwhile stays."""
    await signup_session(client)
    await _presets(client, auth_headers, "Row", "Swim")
    form = _RotationForm((await client.get("/rotation")).text).data
    await _presets(client, auth_headers, "Row", "Swim", "Lift")
    await _put(client, auth_headers, days=[], routines={"Lift": PUSH_ID})
    mine = (await _routine(client, auth_headers))["id"]
    with sync_session() as other:
        user = other.exec(select(User).with_for_update(key_share=True)).one()
        user.preset_routines = {"lift": mine}
        other.add(user)
        other.flush()
        saving = asyncio.create_task(
            client.post("/rotation", data={**form, "routine": [PUSH_ID, ""]})
        )
        while not await _lock_waits():
            assert not saving.done()
            await asyncio.sleep(0.01)
        other.commit()
    assert (await saving).status_code == 303
    assert (await _rules(client, auth_headers))["routines"] == {"Row": PUSH_ID, "Lift": mine}


async def test_links_never_go_past_the_limit(client, auth_headers, monkeypatch):
    """Not even by sending unused ones back: they go first, never a preset's there is."""
    monkeypatch.setattr(rotation, "MAX_LINKS", 3)
    await _presets(client, auth_headers, "A", "B", "C")
    await _put(client, auth_headers, days=[], routines=dict.fromkeys("ABC", PUSH_ID))
    await _presets(client, auth_headers, "D", "E")
    saved = await _put(client, auth_headers, days=[], routines=dict.fromkeys("ABCDE", PUSH_ID))
    assert saved["routines"] == {"D": PUSH_ID, "E": PUSH_ID}
    with sync_session() as s:
        assert len(s.exec(select(User)).one().preset_routines or {}) == 3


@pytest.mark.parametrize(("most", "kept"), [(3, ["A", "B", "C"]), (2, ["A", "B"])])
async def test_unused_links_go_only_past_the_limit(client, auth_headers, monkeypatch, most, kept):
    """Those sent back count once, though they're stored already."""
    monkeypatch.setattr(rotation, "MAX_LINKS", most)
    await _presets(client, auth_headers, "A", "B", "C")
    await _put(client, auth_headers, days=[], routines=dict.fromkeys("ABC", PUSH_ID))
    await _presets(client, auth_headers, "D")
    await _put(client, auth_headers, days=[], routines=dict.fromkeys("AB", PUSH_ID))
    await _presets(client, auth_headers, "A", "B", "C")
    assert list((await _rules(client, auth_headers))["routines"]) == kept


async def test_the_account_deleted_meanwhile(client, auth_headers):
    """Whatever waits for the user's row finds them gone: they aren't logged in."""
    made = (await _routine(client, auth_headers))["id"]
    with sync_session() as deleting:
        deleting.exec(delete(User))
        sent = [
            asyncio.create_task(client.put(RULES, headers=auth_headers, json={"days": DAYS})),
            asyncio.create_task(client.delete(f"{ROUTINES}/{made}", headers=auth_headers)),
        ]
        while not await _lock_waits():
            assert not any(task.done() for task in sent)
            await asyncio.sleep(0.01)
        deleting.commit()
    for r in await asyncio.gather(*sent):
        assert r.status_code == 401


async def test_a_deleted_routine_is_gone_from_its_workouts(client, auth_headers):
    mine = (await _routine(client, auth_headers))["id"]
    sent = await _put(client, auth_headers, routines={LEG: mine, BACK: PUSH_ID})
    await client.delete(f"{ROUTINES}/{mine}", headers=auth_headers)
    assert (await _rules(client, auth_headers))["routines"] == {BACK: PUSH_ID}
    assert (await _put(client, auth_headers, **sent))["routines"] == {BACK: PUSH_ID}
    tomorrow = (await client.get("/api/v1/rotation", headers=auth_headers)).json()["tomorrow"]
    assert LEG in tomorrow["workouts"] and tomorrow["routines"] == []


async def test_two_saves_at_once(client, auth_headers):
    """Each is saved whole: never one's days with the other's routines."""
    sent = [
        {"days": DAYS, "routines": {LEG: PUSH_ID}},
        {"days": DAYS[::-1], "routines": {BACK: PUSH_ID}},
    ]
    await asyncio.gather(*(_put(client, auth_headers, **body) for body in sent))
    now = await _rules(client, auth_headers)
    assert {k: now[k] for k in ("days", "routines")} in sent


# --- Using it -----------------------------------------------------------------------------


async def test_the_days_say_their_routines(client, auth_headers):
    mine = (await _routine(client, auth_headers, name="Legs"))["id"]
    await _put(client, auth_headers, paused=[BACK], routines={LEG: mine, BACK: mine})
    status = (await client.get("/api/v1/rotation", headers=auth_headers)).json()
    assert status["today"]["routines"] == []  # paused
    leg = {"workout": LEG, "routine_id": mine, "name": "Legs"}
    assert status["tomorrow"]["routines"] == [leg]
    home = (await client.get("/api/v1/home", headers=auth_headers)).json()
    assert home["rotation"]["tomorrow"]["routines"] == [leg]


async def test_starting_todays_from_the_pages(client, auth_headers):
    await signup_session(client)
    mine = (await _routine(client, auth_headers, name="Pulls"))["id"]
    await _put(client, auth_headers, routines={BACK: mine, LEG: PUSH_ID})
    link = f'href="/workouts/new?routine_id={mine}"'
    for url in ("/", "/rotation"):
        page = (await client.get(url)).text
        assert link in page and "Start Pulls" in page
        assert f"routine_id={PUSH}" not in page  # tomorrow's
    _add(0, BACK)  # done: nothing to start
    assert link not in (await client.get("/")).text


@pytest.mark.parametrize(
    ("name", "preset", "picked"),
    [
        ("Evening", LEG, True),
        ("leg  day", None, True),
        (LEG, BACK, False),  # it's what it was renamed with that counts
        ("Evening", None, False),
    ],
)
async def test_logging_an_activity_has_its_routine_picked(
    client, auth_headers, name, preset, picked
):
    await signup_session(client)
    await _put(client, auth_headers, routines={LEG: PUSH_ID})
    _add(0, name)
    with sync_session() as s:
        activity = s.exec(select(StravaActivity)).one()
        activity.preset_name = preset
        s.add(activity)
        s.commit()
        url = f"/workouts/new?activity_id={activity.id}"
    form = _Form((await client.get(url)).text).data
    assert form["routine_id"] == [PUSH_ID if picked else ""]
    # One asked for wins; and none stays none, also after an error.
    other = (await _routine(client, auth_headers))["id"]
    again = _Form((await client.get(f"{url}&routine_id={other}")).text).data
    assert again["routine_id"] == [other]
    r = await client.post("/workouts", data={**form, "routine_id": "", "done_on": "2999-01-01"})
    assert r.status_code == 400 and _Form(r.text).data["routine_id"] == [""]


class _RotationForm(HTMLParser):
    """What a browser sends for the rotation's form, unchanged."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.data: dict[str, list[str]] = {}
        self._select = ""
        self.feed(page.split('action="/rotation">', 1)[1].split("</form>", 1)[0])

    def handle_starttag(self, tag, attrs):
        given = dict(attrs)
        if tag == "input" and (given.get("type") != "checkbox" or "checked" in given):
            self.data.setdefault(given["name"], []).append(given["value"])
        elif tag == "select":
            self._select = given["name"]
            self.data.setdefault(self._select, []).append("")
        elif tag == "option" and "selected" in given:
            self.data[self._select][-1] = given["value"]


async def test_the_rotation_page(client, auth_headers):
    await signup_session(client)
    days = [["Planks & Abs", BACK], ["Chest & Tris", LEG]]  # as the page orders them
    rules = {"days": days, "paused": [LEG], "routines": {LEG: PUSH_ID}}
    before = await _put(client, auth_headers, **rules)
    form = _RotationForm((await client.get("/rotation")).text).data
    assert form["routine"][form["workout"].index(LEG)] == PUSH_ID
    # Sent as it came, nothing changes; nor do the routines from a page without them.
    for sent in (form, {k: v for k, v in form.items() if k != "routine"}):
        r = await client.post("/rotation", data=sent)
        assert r.status_code == 303 and await _rules(client, auth_headers) == before
    # An error keeps what was picked.
    count = len(form["workout"])
    picked = {**form, "routine": [PUSH_ID] * count}
    r = await client.post("/rotation", data={**picked, "day": ["7"] * count})
    assert r.status_code == 400 and _RotationForm(r.text).data["routine"] == picked["routine"]
    for bad, said in (("nonsense", "from the list"), (str(uuid.uuid4()), "pick another")):
        r = await client.post("/rotation", data={**form, "routine": [bad] * count})
        assert r.status_code == 400 and said in r.text
    # Without them, an error doesn't lose those there are, once it's put right.
    old = {k: v for k, v in form.items() if k != "routine"}
    r = await client.post("/rotation", data={**old, "day": ["7"] * count})
    assert r.status_code == 400 and _RotationForm(r.text).data["routine"] == form["routine"]
    # Nor are they matched up wrong when some are missing.
    for field in ("routine", "day"):
        r = await client.post("/rotation", data={**form, field: form[field][:1]})
        assert r.status_code == 400 and "Part of the form was missing" in r.text
        assert await _rules(client, auth_headers) == before
    await client.post("/rotation", data={**form, "routine": [""] * count})
    assert await _rules(client, auth_headers) == {**before, "routines": {}}


async def test_the_page_says_what_it_saved(client, auth_headers):
    await signup_session(client)
    form = _RotationForm((await client.get("/rotation")).text).data
    count = len(form["workout"])
    assert set(form["day"]) == {""}  # no rotation yet
    r = await client.post("/rotation", data={**form, "routine": [PUSH_ID] * count})
    assert "routines_saved" in r.headers["location"]
    assert len((await _rules(client, auth_headers))["routines"]) == count
    await _put(client, auth_headers)
    r = await client.post("/rotation", data=form)
    assert "rotation_removed" in r.headers["location"]


# --- Saving a workout as a routine --------------------------------------------------------


async def test_a_workout_as_a_routine(client, auth_headers):
    mine = await _exercise(client, auth_headers)
    entries = [
        {"exercise_id": CURL, "sets": SETS, "note": "slow"},
        {"exercise_id": mine, "sets": [{"duration_s": 60}]},
        {"exercise_id": DOG},
    ]
    logged = await _log(client, auth_headers, name="Tuesday", note="tired", entries=entries)
    workout = f"{WORKOUTS}/{logged['id']}"
    await client.delete(f"{EXERCISES}/{mine}", headers=auth_headers)
    body = {"name": "Mine", "workout_id": logged["id"], "client_id": "r"}
    r = await client.post(ROUTINES, headers=auth_headers, json=body)
    assert r.status_code == 201, r.text
    made = r.json()
    assert (made["name"], made["note"]) == ("Mine", None)
    now = (await client.get(workout, headers=auth_headers)).json()
    assert _what(made["entries"]) == _what(now["entries"])
    assert (made["entries"][1]["name"], made["entries"][1]["exercise_deleted"]) == ("Sled", True)
    # A copy, and a retry gets it back once the workout's gone.
    await client.delete(workout, headers=auth_headers)
    r = await client.post(ROUTINES, headers=auth_headers, json=body)
    assert (r.status_code, r.json()) == (200, made)
    r = await client.post(ROUTINES, headers=auth_headers, json={**body, "client_id": "s"})
    assert r.status_code == 422 and "one of your workouts" in r.json()["detail"]


async def test_each_time_a_deleted_exercise_keeps_its_name(client, auth_headers):
    """Logged as Sled, then as Prowler: so in the routine, in what's logged from it, and in both
    after a change that sends them back."""
    mine = await _exercise(client, auth_headers)
    first, second = ({"exercise_id": mine, "sets": [{"reps": n}]} for n in (5, 10))
    logged = await _log(client, auth_headers, entries=[first])
    await client.patch(f"{EXERCISES}/{mine}", headers=auth_headers, json={"name": "Prowler"})
    body = {"entries": [first, second]}
    await client.patch(f"{WORKOUTS}/{logged['id']}", headers=auth_headers, json=body)
    await client.delete(f"{EXERCISES}/{mine}", headers=auth_headers)
    body = {"name": "x", "workout_id": logged["id"]}
    made = (await client.post(ROUTINES, headers=auth_headers, json=body)).json()
    body = {"routine_id": made["id"]}
    again = (await client.post(WORKOUTS, headers=auth_headers, json=body)).json()
    for found in (made, again):
        assert [e["name"] for e in found["entries"]] == ["Sled", "Prowler"]
    url = f"{ROUTINES}/{made['id']}"
    for entries, names in (
        ([second, first], ["Prowler", "Sled"]),
        ([second, first, first], ["Prowler", "Sled", "Sled"]),
    ):
        r = await client.patch(url, headers=auth_headers, json={"entries": entries})
        assert [e["name"] for e in r.json()["entries"]] == names


async def test_workouts_that_cant_be_one(client, app, auth_headers):
    one = {"exercise_id": CURL, "sets": [{"reps": 1}]}
    most = {**one, "sets": [{"reps": 1}] * SETS_MAX}
    over = {**one, "sets": [{"reps": 1}] * (SETS_MAX + 1)}
    big = await _log(client, auth_headers, entries=[one] * (ENTRIES_MAX + 1))
    long = await _log(client, auth_headers, entries=[over])
    fits = await _log(client, auth_headers, entries=[most] * ENTRIES_MAX)
    async with await other_client(app) as other:
        await signup(other, email="other@example.com")
        theirs = await _log(other, await _headers(other, "other@example.com"), entries=[one])
    for body, said in (
        ({"workout_id": big["id"]}, "51 exercises"),
        ({"workout_id": long["id"]}, "21 sets"),
        ({"workout_id": theirs["id"]}, "one of your workouts"),
        ({"workout_id": fits["id"], "entries": []}, "not both"),
        ({"workout_id": fits["id"], "name": " "}, "a name"),
    ):
        r = await client.post(ROUTINES, headers=auth_headers, json={"name": "x", **body})
        assert r.status_code == 422 and said in r.text, body
    assert _stored() == []
    body = {"name": "x", "workout_id": fits["id"]}
    r = await client.post(ROUTINES, headers=auth_headers, json=body)
    assert r.status_code == 201 and len(r.json()["entries"]) == ENTRIES_MAX


async def test_saving_one_on_the_pages(client, auth_headers):
    await signup_session(client)
    empty = await _log(client, auth_headers)
    assert "Save as a routine" not in (await client.get(f"/workouts/{empty['id']}")).text
    entries = [{"exercise_id": CURL, "sets": SETS}]
    logged = (await _log(client, auth_headers, name="Push", entries=entries))["id"]
    url = f"/routines/new?workout_id={logged}"
    assert url in (await client.get(f"/workouts/{logged}")).text
    form = _Form((await client.get(url)).text).data
    assert (form["name"], form["workout_id"]) == (["Push"], [logged])
    r = await client.post("/routines", data={**form, "name": ""})
    assert r.status_code == 400 and _Form(r.text).data == {**form, "name": [""]}
    sent = [await client.post("/routines", data=form) for _ in range(2)]  # a double click
    assert len({r.headers["location"] for r in sent}) == 1 and len(_stored()) == 1
    assert "routine_from_workout" in sent[0].headers["location"]
    # Its workout goes while the form's open: what was typed is kept, to add without it.
    fresh = _Form((await client.get(url)).text).data
    await _post(client, f"/workouts/{logged}/delete")
    r = await client.post("/routines", data={**fresh, "name": "Typed"})
    again = _Form(r.text).data
    assert r.status_code == 400 and "workout_id" not in again and again["name"] == ["Typed"]
    assert (await client.post("/routines", data=again)).status_code == 303
    for gone in (logged, "nonsense"):
        assert (await client.get(f"/routines/new?workout_id={gone}")).status_code == 404
    with sync_session() as s:
        assert sorted(r.name for r in s.exec(select(Routine))) == ["Push", "Typed"]
