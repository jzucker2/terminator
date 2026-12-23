"""Paging exercises and workouts by cursor: nothing is skipped or repeated when the list changes
between pages, so what a phone pulls whole, with GET /changes after it, is what the server has."""

import json

import pytest

from app.services import paging
from tests.test_changes import _cursor, _pull
from tests.test_changes_workouts import _ids, _ok, _with
from tests.test_routines import EXERCISES, _exercise
from tests.test_workouts import API as WORKOUTS
from tests.test_workouts import CURL, DOG, _log


async def _page(client, headers, url: str, **params) -> dict:
    return await _ok(client.get(url, headers=headers, params=params))


async def _all(client, headers, url: str, **params) -> list[dict]:
    page = await _page(client, headers, url, **params)
    items, total = page["items"], page["total"]
    while page["next_cursor"]:
        page = await _page(client, headers, url, **params, cursor=page["next_cursor"])
        assert page["total"] == total and page["items"]
        items += page["items"]
    assert len(items) == total
    return items


async def test_workouts_in_the_lists_order(client, auth_headers):
    for day in (3, 1, 2, 2, 2, 3, 1):  # days shared, so the time added orders them
        exercise = CURL if day == 2 else DOG
        await _log(client, auth_headers, done_on=f"2026-12-0{day}", entries=_with(exercise))
    whole = await _page(client, auth_headers, WORKOUTS, limit=100)
    assert whole["next_cursor"] is None and len(whole["items"]) == 7
    for limit in range(1, 8):
        assert await _all(client, auth_headers, WORKOUTS, limit=limit) == whole["items"]
    found = await _all(client, auth_headers, WORKOUTS, limit=2, exercise_id=str(CURL))
    assert {w["done_on"] for w in found} == {"2026-12-02"} and len(found) == 3
    # A page by offset says where to go on from too.
    page = await _page(client, auth_headers, WORKOUTS, limit=2, offset=3)
    page = await _page(client, auth_headers, WORKOUTS, limit=2, cursor=page["next_cursor"])
    assert page["items"] == whole["items"][5:] and page["next_cursor"] is None


async def test_exercises_in_the_lists_order(client, auth_headers):
    for name in ("Śled", "sled", "Sled", "ﷺ" * 100, "日本" * 50):  # the same, or long, to sort by
        await _exercise(client, auth_headers, name)
    whole = await _page(client, auth_headers, EXERCISES, limit=500)
    items = await _all(client, auth_headers, EXERCISES, limit=499)
    assert items[:500] == whole["items"] and len(set(_ids(items))) == len(items)
    assert len(await _all(client, auth_headers, EXERCISES, source="own", limit=1)) == 5
    curls = await _page(client, auth_headers, EXERCISES, q="curl", limit=500)
    assert await _all(client, auth_headers, EXERCISES, q="curl", limit=7) == curls["items"]


async def test_workouts_moved_and_deleted_between_pages(client, auth_headers):
    """What a phone holds after pulling them so is what the server has, the renamed exercise
    in each included."""
    mine = await _exercise(client, auth_headers)
    logged = [
        (await _log(client, auth_headers, done_on=f"2026-12-{n:02}", entries=_with(mine)))["id"]
        for n in range(10, 17)
    ]
    cursor = await _cursor(client, auth_headers)
    await _ok(client.patch(f"{EXERCISES}/{mine}", headers=auth_headers, json={"name": "Heavy"}))
    since = (await _pull(client, auth_headers, cursor))["cursor"]
    page = await _page(client, auth_headers, WORKOUTS, limit=3)
    phone = {w["id"]: w for w in page["items"]}
    assert [*phone] == logged[:3:-1]
    move = {"done_on": "2026-12-01"}
    await _ok(client.patch(f"{WORKOUTS}/{logged[6]}", headers=auth_headers, json=move))
    await _ok(client.delete(f"{WORKOUTS}/{logged[5]}", headers=auth_headers))
    await _ok(client.delete(f"{WORKOUTS}/{logged[4]}", headers=auth_headers))  # where it ended
    while page["next_cursor"]:
        page = await _page(client, auth_headers, WORKOUTS, limit=3, cursor=page["next_cursor"])
        phone |= {w["id"]: w for w in page["items"]}
    got = await _pull(client, auth_headers, since)
    phone = {k: w for k, w in phone.items() if k not in got["deleted"]["workouts"]}
    phone |= {w["id"]: w for w in got["workouts"]}
    now = (await _page(client, auth_headers, WORKOUTS, limit=100))["items"]
    assert phone == {w["id"]: w for w in now} and len(now) == 5


async def test_an_exercise_deleted_and_renamed_between_pages(client, auth_headers):
    first = await _exercise(client, auth_headers, "AAA first")
    second = await _exercise(client, auth_headers, "AAA second")
    since = (await _pull(client, auth_headers))["cursor"]
    page = await _page(client, auth_headers, EXERCISES, limit=500)
    phone = {e["id"]: e for e in page["items"]}
    await _ok(client.delete(f"{EXERCISES}/{first}", headers=auth_headers))
    await _ok(client.patch(f"{EXERCISES}/{second}", headers=auth_headers, json={"name": "Zzz"}))
    while page["next_cursor"]:
        page = await _page(client, auth_headers, EXERCISES, limit=500, cursor=page["next_cursor"])
        phone |= {e["id"]: e for e in page["items"]}
    got = await _pull(client, auth_headers, since)
    phone = {k: e for k, e in phone.items() if k not in got["deleted"]["exercises"]}
    phone |= {e["id"]: e for e in got["exercises"]}
    now = await _all(client, auth_headers, EXERCISES, limit=500)
    assert phone == {e["id"]: e for e in now}


async def test_ranks_no_search_gives(client, auth_headers):
    for rank, status in ((-1, 422), (0, 200), (3, 200), (4, 422)):
        cursor = paging.encode_key("exercises", rank, "sled", str(CURL))
        params = {"q": "curl", "cursor": cursor}
        r = await client.get(EXERCISES, headers=auth_headers, params=params)
        assert r.status_code == status, rank


async def test_exercises_crossing_where_a_page_ended(client, auth_headers):
    """The one renamed may come twice or not at all; GET /changes makes up for it."""
    names = ("Alpha", "Beta", "Gamma")
    alpha, beta, gamma = [await _exercise(client, auth_headers, name) for name in names]
    since = (await _pull(client, auth_headers))["cursor"]
    page = await _page(client, auth_headers, EXERCISES, source="own", limit=1)
    seen = _ids(page["items"])
    for item, name in ((alpha, "Zed"), (gamma, "Aaron")):
        await _ok(client.patch(f"{EXERCISES}/{item}", headers=auth_headers, json={"name": name}))
    while page["next_cursor"]:
        params = {"source": "own", "limit": 1, "cursor": page["next_cursor"]}
        page = await _page(client, auth_headers, EXERCISES, **params)
        seen += _ids(page["items"])
    assert seen == [alpha, beta, alpha]
    got = await _pull(client, auth_headers, since)
    assert {alpha, gamma} <= set(_ids(got["exercises"]))


async def test_nothing_after_it_any_more(client, auth_headers):
    logged = [(await _log(client, auth_headers, done_on=f"2026-12-0{n}"))["id"] for n in (1, 2)]
    cursor = (await _page(client, auth_headers, WORKOUTS, limit=1))["next_cursor"]
    await _ok(client.delete(f"{WORKOUTS}/{logged[0]}", headers=auth_headers))
    page = await _page(client, auth_headers, WORKOUTS, limit=1, cursor=cursor)
    assert page == {"items": [], "total": 1, "next_cursor": None}


@pytest.mark.parametrize(("url", "name"), [(WORKOUTS, "workouts"), (EXERCISES, "exercises")])
async def test_cursors_it_never_gave(client, auth_headers, url, name):
    await _log(client, auth_headers)
    key = ("2026-12-01", "2026-12-01T10:00:00+00:00", str(CURL))
    bad = [
        "",
        "nope",
        "é",
        paging.encode_key("other", *key),
        paging.encode_key(name, *key[:2]),
        paging.encode_key(name, "2026-12-01", "2026-12-01T10:00:00", str(CURL)),  # no zone
        paging.encode_key(name, "2026-13-01", *key[1:]),
        paging.encode_key(name, *key[:2], "\0"),
        paging.encode_key(name, *key[:2], ""),
        paging.encode_key(name, *key[:2], str(CURL).upper()),
        paging.encode_key(name, "0", "x", str(CURL)),
        paging.encode_key(name, True, "x", str(CURL)),
        "W10",  # []
        "MTI",  # 12
        "e30",  # {}
    ]
    if name == "exercises":
        bad.append(paging.encode_key("workouts", *key))
        ids = ("oops", "", "\0", str(CURL).upper())
        bad += [paging.encode_key(name, 0, "sled", bad_id) for bad_id in ids]
        # Only a search ranks what it finds.
        bad += [paging.encode_key(name, rank, "sled", str(CURL)) for rank in (-1, 1, 4, 10**30)]
    for cursor in bad:
        r = await client.get(url, headers=auth_headers, params={"cursor": cursor})
        assert r.status_code == 422, cursor
        assert r.json()["detail"] == "Not a cursor this server gave", json.dumps(cursor)
    good = (
        paging.encode_key(name, *key)
        if name == "workouts"
        else paging.encode_key(name, 0, "sled", str(CURL))
    )
    r = await client.get(url, headers=auth_headers, params={"cursor": good, "offset": 1})
    assert r.status_code == 422 and "not both" in r.json()["detail"]
    r = await client.get(url, headers=auth_headers, params={"cursor": good})
    assert r.status_code == 200
