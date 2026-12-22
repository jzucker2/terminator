"""Exercises and yoga poses: the built-in library, users' own and their versions of the
library's, through the API and the pages, and that they stay their owner's."""

import asyncio
import re
import uuid
from html.parser import HTMLParser
from pathlib import Path

import pytest
from sqlmodel import delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.db import sync_session
from app.models import Exercise
from app.models.exercise import (
    CATEGORIES,
    ExerciseCategory,
    ExerciseCreate,
    ExerciseKind,
    ExerciseSource,
)
from app.services import exercises
from app.services.exercise_library import DATA, item_id, library
from app.web.session import CSRF_FIELD
from tests.test_web import csrf, other_client, signup

API = "/api/v1/exercises"
CURL = item_id(ExerciseKind.exercise, "Barbell_Curl")
DOG = next(i.id for i in library().values() if i.name == "Downward-Facing Dog Pose")


def _stored() -> int:
    with sync_session() as s:
        return len(s.exec(select(Exercise)).all())


async def _find(client, headers, **params) -> list[str]:
    r = await client.get(API, headers=headers, params=params)
    assert r.status_code == 200, r.text
    return [item["name"] for item in r.json()["items"]]


# --- The library --------------------------------------------------------------------------


@pytest.mark.no_database
def test_the_library_is_whole_and_could_be_saved_as_it_is():
    items = list(library().values())
    assert sum(i.kind == ExerciseKind.exercise for i in items) == 897
    assert sum(i.kind == ExerciseKind.pose for i in items) == 290
    for item in items:
        assert item.source == ExerciseSource.library
        assert item.category in CATEGORIES[item.kind]
        # Within the limits, and nothing is lost by cleaning it: changing one field of any of
        # them never fails over, or alters, the others.
        content = item.model_dump(include=set(exercises.CONTENT))
        ExerciseCreate.model_validate(content | {"kind": item.kind})
        assert exercises._clean(item.kind, content)["name"] == item.name


@pytest.mark.no_database
def test_ids_never_change():
    """Users' versions are stored under them, and what they logged refers to them. An id here
    that's gone or different breaks those for good: keep it. New items are only ever added, a
    line each (`released_exercise_ids.txt`: id, kind, name when released)."""
    assert str(CURL) == "683b06f2-1662-5b1e-887b-68298986271f"
    assert str(DOG) == "60deadef-3117-5ed3-9bc6-cb6c0686de05"
    lines = (Path(__file__).parent / "released_exercise_ids.txt").read_text().splitlines()
    released = {uuid.UUID(line.split("\t")[0]): line.split("\t")[1] for line in lines}
    assert len(released) == len(lines) >= 1187
    now = {item.id: item.kind.value for item in library().values()}
    assert released.items() <= now.items(), "a released exercise's id is gone"
    assert now.keys() <= released.keys(), "new ones: add them to released_exercise_ids.txt"


@pytest.mark.no_database
def test_licences():
    """The poses carry the credit CC BY-SA asks for, and its text is beside them; of the
    exercises, only facts are here (their instructions and pictures aren't free to use)."""
    for item in library().values():
        if item.kind == ExerciseKind.pose:
            assert item.attribution and "CC BY-SA 4.0" in item.attribution
        else:
            assert (item.description, item.cues, item.attribution) == (None, [], None)
    assert "Attribution-ShareAlike 4.0" in (DATA / "LICENSE-poses").read_text()


@pytest.mark.no_database
def test_every_category_belongs_to_one_kind():
    every = [c for categories in CATEGORIES.values() for c in categories]
    assert sorted(every) == sorted(ExerciseCategory)


# --- Finding ------------------------------------------------------------------------------


async def test_it_needs_a_login(client):
    assert (await client.get(API)).status_code == 401


async def test_searching(client, auth_headers):
    assert (await _find(client, auth_headers, q="barbell curl"))[0] == "Barbell Curl"
    # Hyphens, accents, case, and words run together or apart don't matter.
    assert "Downward-Facing Dog Pose" in await _find(client, auth_headers, q="DOWNWARD facing")
    assert "Pushups" in await _find(client, auth_headers, q="pushup")
    assert "Downward-Facing Dog Pose" in await _find(client, auth_headers, q="ádho mukha shvan")
    assert await _find(client, auth_headers, q="no such thing") == []
    assert await _find(client, auth_headers, q="--") == []


async def test_filters_and_pages(client, auth_headers):
    async def total(**params) -> int:
        return (await client.get(API, headers=auth_headers, params=params)).json()["total"]

    assert await total() == 897 + 290
    assert await total(kind="pose") == 290
    r = await client.get(
        API,
        headers=auth_headers,
        params={"muscle": "biceps", "equipment": "barbell", "level": "beginner", "limit": 500},
    )
    assert r.json()["items"]
    for item in r.json()["items"]:
        assert "biceps" in item["muscles"] + item["secondary_muscles"]
        assert (item["equipment"], item["level"]) == ("barbell", "beginner")
    first = await _find(client, auth_headers, limit=5)
    assert (
        await _find(client, auth_headers, limit=3, offset=2)
        == (await _find(client, auth_headers, limit=5))[2:]
    )
    assert first == sorted(first, key=exercises._plain)
    for bad in ({"muscle": "wings"}, {"limit": 501}, {"kind": "dance"}):
        assert (await client.get(API, headers=auth_headers, params=bad)).status_code == 422


# --- Their own ----------------------------------------------------------------------------


async def test_add_change_and_delete_one(client, auth_headers):
    body = {
        "name": "  Sled   push ",
        "category": "strongman",
        "muscles": ["quadriceps", "glutes", "quadriceps"],
        "secondary_muscles": ["glutes", "calves"],
        "cues": [" stay low ", "", "short steps"],
        "description": "Lean in.\r\nDrive.\x00",
    }
    r = await client.post(API, headers=auth_headers, json=body)
    assert r.status_code == 201, r.text
    item = r.json()
    assert (item["name"], item["kind"], item["source"]) == ("Sled push", "exercise", "own")
    assert item["muscles"] == ["quadriceps", "glutes"]
    assert item["secondary_muscles"] == ["calves"]
    assert item["cues"] == ["stay low", "short steps"]
    assert item["description"] == "Lean in.\nDrive."
    assert item["attribution"] is None
    assert await _find(client, auth_headers, source="own") == ["Sled push"]

    url = f"{API}/{item['id']}"
    r = await client.patch(url, headers=auth_headers, json={"cues": None, "level": "expert"})
    assert (r.json()["cues"], r.json()["level"], r.json()["name"]) == ([], "expert", "Sled push")
    # A helper that becomes a main muscle isn't listed twice.
    r = await client.patch(url, headers=auth_headers, json={"muscles": ["calves"]})
    assert (r.json()["muscles"], r.json()["secondary_muscles"]) == (["calves"], [])
    assert (await client.get(url, headers=auth_headers)).json() == r.json()

    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    for again in (client.get, client.delete):
        assert (await again(url, headers=auth_headers)).status_code == 404
    r = await client.patch(url, headers=auth_headers, json={"name": "x"})
    assert r.status_code == 404


@pytest.mark.parametrize(
    "bad",
    [
        {"name": " \u200b "},
        {"name": None},
        {"category": "inversion"},  # a pose's
        {"muscles": ["wings"]},
        {"hold_s": 0},
        {"hold_s": 3601},
        {"hold_s": True},
        {"cues": ["x" * 201]},
        {"cues": ["x"] * 21},
    ],
)
async def test_what_cant_be_saved(client, auth_headers, bad):
    r = await client.post(API, headers=auth_headers, json={"name": "Mine", **bad})
    assert r.status_code == 422, r.text
    r = await client.patch(f"{API}/{CURL}", headers=auth_headers, json=bad)
    assert r.status_code == 422, r.text
    assert _stored() == 0


@pytest.mark.parametrize("bad", ['"hold_s": 1e999', '"hold_s": NaN', '"name": "\\ud800"'])
async def test_what_cant_be_sent_back_is_still_a_422(client, auth_headers, bad):
    """The answer says what was sent: also when JSON or UTF-8 can't hold it as it was."""
    headers = {**auth_headers, "Content-Type": "application/json"}
    body = f'{{"name": "T", {bad}}}'
    for r in (
        await client.post(API, headers=headers, content=body),
        await client.patch(f"{API}/{CURL}", headers=headers, content=body),
    ):
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["loc"][0] == "body"
    assert _stored() == 0


async def test_a_body_that_isnt_utf8_is_still_a_422(client, auth_headers):
    headers = {**auth_headers, "Content-Type": "text/plain; charset=iso-8859-1"}
    for r in (
        await client.post(API, headers=headers, content="café".encode("latin-1")),
        await client.patch(f"{API}/{CURL}", headers=headers, content="café".encode("latin-1")),
    ):
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["input"] == "caf\\xe9"


async def test_a_client_id_that_cant_be_stored_is_refused(client, auth_headers):
    body = {"name": "Mine", "client_id": "a\0b"}
    assert (await client.post(API, headers=auth_headers, json=body)).status_code == 422


async def test_the_limit_holds_for_different_ones_at_once(client, auth_headers, monkeypatch):
    """Added and changed ones share it, so both wait for each other."""
    monkeypatch.setattr(exercises, "MAX_PER_USER", 2)
    built_in = list(library())[:4]
    results = await asyncio.gather(
        *(client.post(API, headers=auth_headers, json={"name": f"Mine {n}"}) for n in range(4)),
        *(
            client.patch(f"{API}/{i}", headers=auth_headers, json={"name": "Changed"})
            for i in built_in
        ),
    )
    assert sorted(r.status_code for r in results)[2:] == [422] * 6
    assert _stored() == 2


async def test_muscles_changed_at_once_are_never_in_both_lists(client, auth_headers):
    urls = []
    for n in range(5):
        r = await client.post(API, headers=auth_headers, json={"name": f"Mine {n}"})
        urls.append(f"{API}/{r.json()['id']}")
    await asyncio.gather(
        *(
            client.patch(url, headers=auth_headers, json={field: ["chest"]})
            for url in urls
            for field in ("muscles", "secondary_muscles")
        )
    )
    for url in urls:
        item = (await client.get(url, headers=auth_headers)).json()
        assert (item["muscles"], item["secondary_muscles"]) == (["chest"], [])


async def test_one_undone_right_after_its_saved_still_gets_its_answer(
    client, auth_headers, monkeypatch
):
    """A delete waiting for the change goes in as soon as it commits, before the answer."""
    commit = AsyncSession.commit

    async def commit_then_deleted(session: AsyncSession) -> None:
        await commit(session)
        with sync_session() as s:
            s.exec(delete(Exercise))
            s.commit()

    monkeypatch.setattr(AsyncSession, "commit", commit_then_deleted)
    r = await client.patch(f"{API}/{CURL}", headers=auth_headers, json={"name": "Curl"})
    assert (r.status_code, r.json()["name"], r.json()["id"]) == (200, "Curl", str(CURL))
    r = await client.post(API, headers=auth_headers, json={"name": "Mine"})
    assert (r.status_code, r.json()["name"]) == (201, "Mine")
    assert _stored() == 0


async def test_one_sent_again_is_added_once(client, auth_headers, monkeypatch):
    monkeypatch.setattr(exercises, "MAX_PER_USER", 1)
    body = {"name": "Sled push", "client_id": "one"}
    results = await asyncio.gather(
        *(client.post(API, headers=auth_headers, json=body) for _ in range(5))
    )
    assert sorted(r.status_code for r in results) == [200, 200, 200, 200, 201]
    assert len({r.json()["id"] for r in results}) == 1
    # A retry gets its answer whatever else it says, at the limit too; anything new doesn't.
    again = await client.post(API, headers=auth_headers, json={**body, "name": " "})
    assert again.status_code == 200 and again.json() == results[0].json()
    assert again.json()["client_id"] == "one"
    r = await client.post(API, headers=auth_headers, json={"name": "Other", "client_id": "two"})
    assert r.status_code == 422 and "already have 1" in r.json()["detail"]
    r = await client.patch(f"{API}/{CURL}", headers=auth_headers, json={"name": "Curl"})
    assert r.status_code == 422
    assert _stored() == 1


# --- Their version of a library item ------------------------------------------------------


async def test_changing_a_library_item_keeps_its_id_and_can_be_undone(client, auth_headers):
    url = f"{API}/{DOG}"
    before = (await client.get(url, headers=auth_headers)).json()
    r = await client.patch(url, headers=auth_headers, json={"name": "Down dog", "hold_s": 60})
    assert r.status_code == 200, r.text
    changed = r.json()
    assert changed == {**before, "name": "Down dog", "hold_s": 60, "source": "customized"}
    assert changed["attribution"]  # still made from the library's
    assert (await client.get(url, headers=auth_headers)).json() == changed
    # In the library's place, not beside it.
    assert await _find(client, auth_headers, source="customized") == ["Down dog"]
    assert "Downward-Facing Dog Pose" not in await _find(client, auth_headers, q="shvanasana")
    # Changed again: the same one.
    r = await client.patch(url, headers=auth_headers, json={"level": "beginner"})
    assert (r.json()["name"], r.json()["level"]) == ("Down dog", "beginner")
    assert _stored() == 1

    for _ in range(2):  # undone; again, nothing to undo (a retry)
        assert (await client.delete(url, headers=auth_headers)).status_code == 204
        assert (await client.get(url, headers=auth_headers)).json() == before


async def test_saving_a_library_item_as_it_came_stores_nothing(client, auth_headers):
    url = f"{API}/{CURL}"
    r = await client.patch(url, headers=auth_headers, json={"name": "Barbell Curl"})
    assert (r.status_code, r.json()["source"]) == (200, "library")
    assert _stored() == 0


async def test_two_changes_at_once_both_count(client, auth_headers):
    url = f"{API}/{CURL}"
    results = await asyncio.gather(
        client.patch(url, headers=auth_headers, json={"description": "Slowly."}),
        client.patch(url, headers=auth_headers, json={"hold_s": 5}),
    )
    assert [r.status_code for r in results] == [200, 200]
    item = (await client.get(url, headers=auth_headers)).json()
    assert (item["description"], item["hold_s"]) == ("Slowly.", 5)
    assert _stored() == 1


async def test_they_are_each_users_own(client, app):
    await signup(client)
    token = csrf(client)
    r = await client.post("/exercises", data={"name": "Mine", CSRF_FIELD: token})
    mine = r.headers["location"].split("?")[0]
    await client.post(f"/exercises/{CURL}", data={"name": "My curl", CSRF_FIELD: token})
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        assert (await other.get(mine)).status_code == 404
        theirs = csrf(other)
        for path in (mine, f"{mine}/delete"):
            r = await other.post(path, data={"name": "x", CSRF_FIELD: theirs})
            assert r.status_code == 404
        assert "My curl" not in (await other.get(f"/exercises/{CURL}")).text
        await other.post(f"/exercises/{CURL}/delete", data={CSRF_FIELD: theirs})
    assert _stored() == 2


# --- The pages ----------------------------------------------------------------------------


async def test_the_list_page_searches_and_filters(client):
    await signup(client)
    page = (await client.get("/exercises")).text
    assert "1,187 found" in page and "Page 1 of 24" in page
    page = (await client.get("/exercises", params={"q": "savasana", "kind": "pose"})).text
    assert "Open Yoga Poses</a>" in page  # the credit
    assert 'value="savasana"' in page
    # An empty or unknown choice is no filter.
    assert "1,187 found" in (await client.get("/exercises?muscle=&level=nope")).text
    r = await client.get("/exercises?q=curl", headers={"HX-Request": "true"})
    assert "<html" not in r.text and "Barbell Curl" in r.text and "Open Yoga" not in r.text
    assert "Nothing matches" in (await client.get("/exercises?q=zzzz")).text


async def test_the_last_page_is_worked_out_in_one_read(client, monkeypatch):
    """Not from a count that something deleted meanwhile makes wrong."""
    await signup(client)
    reads = []
    everything = exercises._all

    async def counted(session, user_id):
        reads.append(user_id)
        return await everything(session, user_id)

    monkeypatch.setattr(exercises, "_all", counted)
    assert "Page 24 of 24" in (await client.get("/exercises?page=99")).text
    assert len(reads) == 1


@pytest.mark.parametrize("headers", [{}, {"HX-Request": "true"}])
async def test_a_page_past_the_end_shows_the_last_one(client, headers):
    await signup(client)
    page = (await client.get("/exercises?kind=pose&page=99", headers=headers)).text
    assert "290 found" in page and "Page 6 of 6" in page and "Nothing matches" not in page
    assert 'href="/exercises?kind=pose&amp;page=5"' in page  # and a way back
    # Nothing to show at all is still said so.
    assert "Nothing matches" in (await client.get("/exercises?q=zzzz&page=9", headers=headers)).text


async def test_adding_changing_and_deleting_on_the_pages(client):
    await signup(client)
    token = csrf(client)
    page = (await client.get("/exercises/new?kind=pose")).text
    client_id = re.search(r'name="client_id" value="([^"]+)"', page)
    assert client_id and "Sanskrit name" in page and "Equipment" not in page
    form = {
        CSRF_FIELD: token,
        "kind": "pose",
        "client_id": client_id[1],
        "name": "Sleepy <pigeon>",
        "category": "floor",
        "muscles": ["glutes", "hip_flexors"],
        "cues": "breathe\r\n\r\nmelt",
        "hold_s": "90",
    }
    r = await client.post("/exercises", data=form)
    assert r.status_code == 303, r.text
    again = await client.post("/exercises", data=form)  # a double click
    assert again.headers["location"] == r.headers["location"] and _stored() == 1
    url = r.headers["location"].split("?")[0]
    page = (await client.get(url)).text
    assert "Sleepy &lt;pigeon&gt;" in page and "<li>melt</li>" in page and "90 seconds" in page
    assert "Glutes, Hip flexors" in page and "Open Yoga Poses" not in page

    # An error keeps what was typed.
    r = await client.post(url, data={**form, "name": "Kept", "hold_s": "soon"})
    assert r.status_code == 400 and 'value="Kept"' in r.text and "Usually held:" in r.text
    r = await client.post(url, data={CSRF_FIELD: token, "name": "Pigeon"})
    assert r.status_code == 303
    assert "<li>melt</li>" not in (await client.get(url)).text  # cleared, as the form was
    r = await client.post(f"{url}/delete", data={CSRF_FIELD: token})
    assert r.headers["location"].startswith("/exercises?")
    assert (await client.get(url)).status_code == 404


class _Form(HTMLParser):
    """What a browser would send for the edit form on a page, unchanged."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.data: dict[str, list[str]] = {}
        self._field = ""  # the select or textarea it's in
        self._text = False  # in a textarea
        self.feed(page.split('class="stack">', 1)[1].split("</form>", 1)[0])

    def handle_starttag(self, tag, attrs):
        given = dict(attrs)
        if tag == "input" and (given.get("type") != "checkbox" or "checked" in given):
            value = given["value"]
            if given.get("type") == "text":  # one line: a browser drops the breaks
                value = value.replace("\r", "").replace("\n", "")
            self.data.setdefault(given["name"], []).append(value)
        elif tag in ("select", "textarea"):
            self._field = given["name"]
            self.data[self._field] = [""]
        elif tag == "option" and "selected" in given:
            self.data[self._field] = [given["value"]]
        self._text = tag == "textarea"

    def handle_data(self, data):
        if self._text:
            self.data[self._field] = [data.replace("\n", "\r\n")]

    def handle_endtag(self, tag):
        self._text = False


# A pose with every field, and an exercise whose muscles aren't in the page's order.
JOGGING = next(i.id for i in library().values() if i.name == "Aqua Jogging")


@pytest.mark.parametrize("item_id", [DOG, JOGGING])
async def test_the_form_sent_as_it_came_changes_nothing(client, item_id):
    """So everything it shows is right, and only what's changed is kept as theirs."""
    await signup(client)
    url = f"/exercises/{item_id}"
    before = library()[item_id]
    form = _Form((await client.get(url)).text).data
    assert form["name"] == [before.name] and set(form["muscles"]) == set(before.muscles)
    assert (await client.post(url, data=form)).status_code == 303
    assert _stored() == 0

    await client.post(url, data={**form, "name": "Mine now"})
    with sync_session() as s:
        stored = s.exec(select(Exercise)).one()
        for field in set(exercises.CONTENT) - {"name"}:
            assert getattr(stored, field) == getattr(before, field), field
    page = (await client.get(url)).text
    assert "Mine now" in page and "Undo my changes" in page
    r = await client.post(f"{url}/delete", data={CSRF_FIELD: csrf(client)})
    assert r.headers["location"].startswith(f"{url}?")
    page = (await client.get(url)).text
    assert before.name in page and "Undo my changes" not in page and _stored() == 0


async def test_a_description_at_the_limit_can_be_saved_from_the_form(client, auth_headers):
    """Browsers send each line break as two characters; it's one here."""
    text = "a" * 2499 + "\n" + "b" * 2500
    r = await client.post(API, headers=auth_headers, json={"name": "Long", "description": text})
    assert r.status_code == 201, r.text
    await client.get("/login")
    await client.post(
        "/login",
        data={
            "email": "runner@example.com",
            "password": "hunter2hunter2",
            CSRF_FIELD: csrf(client),
        },
    )
    url = f"/exercises/{r.json()['id']}"
    form = _Form((await client.get(url)).text).data
    assert len(form["description"][0]) == 5001
    assert (await client.post(url, data={**form, "name": "Longer"})).status_code == 303
    item = (await client.get(f"/api/v1{url}", headers=auth_headers)).json()
    assert (item["name"], item["description"]) == ("Longer", text)


async def test_a_library_exercise_says_it_has_no_instructions(client):
    await signup(client)
    assert "come without instructions" in (await client.get(f"/exercises/{CURL}")).text
    assert (await client.get(f"/exercises/{uuid.uuid4()}")).status_code == 404
