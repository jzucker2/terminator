"""Injuries and their check-ins: the API, the pages, the course beside activities, and that
they stay their owner's."""

import itertools
import re
from datetime import date, datetime, time, timedelta

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import Injury, InjuryCheckIn, StravaActivity, User
from app.services import injuries
from tests.test_web import csrf, other_client, signup

API = "/api/v1/injuries"
TODAY = date(2026, 12, 9)
_ids = itertools.count(5000)


@pytest.fixture(autouse=True)
def _fixed_day(clock) -> None:
    clock(datetime.combine(TODAY, time(20), get_settings().timezone))


def _ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def _activity(days_ago: int, name: str, local_name: str | None = None) -> None:
    when = datetime.combine(TODAY - timedelta(days=days_ago), time(7), get_settings().timezone)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        s.add(
            StravaActivity(
                strava_id=next(_ids),
                user_id=user.id,
                name=name,
                local_name=local_name,
                sport_type="Run",
                start_date=when,
                raw={},
            )
        )
        s.commit()


async def _create(client, headers, **fields) -> dict:
    body = {"name": "Sprained ankle", "body_part": "Ankle", "started_on": _ago(10), **fields}
    r = await client.post(API, headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def test_add_change_end_and_delete(client, auth_headers):
    injury = await _create(client, auth_headers, name="  Sprained ankle ", note=" rolled it ")
    assert (injury["name"], injury["note"], injury["ended_on"]) == (
        "Sprained ankle",
        "rolled it",
        None,
    )
    assert injury["check_ins"] == [] and injury["last_check_in"] is None
    url = f"{API}/{injury['id']}"

    r = await client.patch(url, headers=auth_headers, json={"ended_on": _ago(1)})
    assert r.status_code == 200 and r.json()["ended_on"] == _ago(1)
    assert r.json()["body_part"] == "Ankle"  # unchanged: not given
    r = await client.patch(url, headers=auth_headers, json={"ended_on": None, "body_part": ""})
    assert (r.json()["ended_on"], r.json()["body_part"]) == (None, None)  # current again

    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    assert (await client.get(url, headers=auth_headers)).status_code == 404


async def test_current_ones_first(client, auth_headers):
    await _create(client, auth_headers, name="Old knee", started_on=_ago(300), ended_on=_ago(200))
    await _create(client, auth_headers, name="Shin splints", started_on=_ago(20))
    await _create(client, auth_headers, name="Back", started_on=_ago(5))
    await _create(
        client, auth_headers, name="Older wrist", started_on=_ago(900), ended_on=_ago(800)
    )
    names = [i["name"] for i in (await client.get(API, headers=auth_headers)).json()]
    assert names == ["Back", "Shin splints", "Old knee", "Older wrist"]


@pytest.mark.parametrize(
    ("fields", "detail"),
    [
        ({"started_on": _ago(-1)}, "can't start after today"),
        ({"ended_on": _ago(11)}, "over before it started"),
        ({"ended_on": _ago(-1)}, "over after today"),
        ({"name": "   "}, "Say what it is"),
    ],
)
async def test_refused_injuries(client, auth_headers, fields, detail):
    body = {"name": "Knee", "started_on": _ago(10), **fields}
    r = await client.post(API, headers=auth_headers, json=body)
    assert r.status_code == 422 and detail in r.text


async def test_changes_are_checked_too(client, auth_headers):
    injury = await _create(client, auth_headers)
    url = f"{API}/{injury['id']}"
    for body, detail in [
        ({"started_on": None}, "Say when it started"),
        ({"name": None}, "Say what it is"),
        ({"started_on": _ago(-1)}, "can't start after today"),
        ({"ended_on": _ago(20)}, "over before it started"),
    ]:
        r = await client.patch(url, headers=auth_headers, json=body)
        assert r.status_code == 422 and detail in r.text, body
    body = (await client.get(url, headers=auth_headers)).json()
    assert (body["name"], body["started_on"]) == ("Sprained ankle", _ago(10))  # unchanged


async def test_it_cant_start_after_its_first_check_in(client, auth_headers):
    injury = await _create(client, auth_headers)  # started 10 days ago
    url = f"{API}/{injury['id']}"
    r = await client.post(
        f"{url}/check-ins", headers=auth_headers, json={"pain": 5, "checked_on": _ago(6)}
    )
    check_in = r.json()["id"]
    r = await client.patch(url, headers=auth_headers, json={"started_on": _ago(5)})
    assert r.status_code == 422 and "after its first check-in (3 Dec 2026)" in r.text
    for day in (6, 8, 12):  # on the check-in's day, or before it
        r = await client.patch(url, headers=auth_headers, json={"started_on": _ago(day)})
        assert r.status_code == 200, day
    await client.delete(f"{url}/check-ins/{check_in}", headers=auth_headers)
    r = await client.patch(url, headers=auth_headers, json={"started_on": _ago(2)})
    assert r.status_code == 200  # no check-ins left to leave out


async def test_at_most_so_many(client, auth_headers, monkeypatch):
    monkeypatch.setattr(injuries, "MAX_PER_USER", 1)
    await _create(client, auth_headers)
    r = await client.post(API, headers=auth_headers, json={"name": "B", "started_on": _ago(1)})
    assert r.status_code == 422 and "already have 1" in r.text


async def test_check_ins(client, auth_headers):
    injury = await _create(client, auth_headers)
    url = f"{API}/{injury['id']}/check-ins"
    r = await client.post(url, headers=auth_headers, json={"pain": 6, "checked_on": _ago(3)})
    assert r.status_code == 201
    first = r.json()
    r = await client.post(url, headers=auth_headers, json={"feeling": "better", "note": " ok "})
    assert r.status_code == 201
    assert (r.json()["checked_on"], r.json()["note"]) == (TODAY.isoformat(), "ok")  # today
    body = (await client.get(f"{API}/{injury['id']}", headers=auth_headers)).json()
    assert [c["checked_on"] for c in body["check_ins"]] == [TODAY.isoformat(), _ago(3)]
    assert body["last_check_in"]["feeling"] == "better"
    listed = (await client.get(API, headers=auth_headers)).json()
    assert listed[0]["last_check_in"]["feeling"] == "better"

    r = await client.delete(f"{url}/{first['id']}", headers=auth_headers)
    assert r.status_code == 204
    assert (await client.delete(f"{url}/{first['id']}", headers=auth_headers)).status_code == 404


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"note": "  "}, "needs a pain score"),
        ({"pain": 11}, "less than or equal to 10"),
        ({"pain": 2, "checked_on": _ago(-1)}, "after today"),
        ({"pain": 2, "checked_on": _ago(11)}, "before the injury started"),
        ({"feeling": "meh"}, "better"),
    ],
)
async def test_refused_check_ins(client, auth_headers, body, detail):
    injury = await _create(client, auth_headers)
    r = await client.post(f"{API}/{injury['id']}/check-ins", headers=auth_headers, json=body)
    assert r.status_code == 422 and detail in r.text


async def test_course_puts_check_ins_beside_activities(client, auth_headers):
    injury = await _create(client, auth_headers, started_on=_ago(5))
    url = f"{API}/{injury['id']}"
    await client.post(
        f"{url}/check-ins", headers=auth_headers, json={"pain": 7, "checked_on": _ago(4)}
    )
    late = await client.post(
        f"{url}/check-ins", headers=auth_headers, json={"pain": 3, "checked_on": _ago(1)}
    )
    _activity(6, "Before it")  # before it started: not in its course
    _activity(4, "Strava name", local_name="Easy Run")
    _activity(2, "Long Run")
    days = (await client.get(f"{url}/course", headers=auth_headers)).json()
    assert [d["date"] for d in days] == [_ago(1), _ago(2), _ago(4)]
    assert [c["pain"] for c in days[0]["check_ins"]] == [3] and days[0]["activities"] == []
    assert [a["name"] for a in days[1]["activities"]] == ["Long Run"]
    assert days[2]["check_ins"][0]["pain"] == 7
    assert [a["name"] for a in days[2]["activities"]] == ["Easy Run"]  # as shown here

    await client.patch(url, headers=auth_headers, json={"ended_on": _ago(3)})
    days = (await client.get(f"{url}/course", headers=auth_headers)).json()
    # Over, with a check-in since: its course reaches that check-in.
    assert [d["date"] for d in days] == [_ago(1), _ago(2), _ago(4)]
    await client.delete(f"{url}/check-ins/{late.json()['id']}", headers=auth_headers)
    days = (await client.get(f"{url}/course", headers=auth_headers)).json()
    assert [d["date"] for d in days] == [_ago(4)]  # without it, the course stops at its end


async def test_only_their_owner_sees_them(client, auth_headers, app):
    injury = await _create(client, auth_headers)
    async with await other_client(app) as other:
        await other.post(
            "/api/v1/auth/register", json={"email": "other@example.com", "password": "x" * 12}
        )
        token = (
            await other.post(
                "/api/v1/auth/login", data={"username": "other@example.com", "password": "x" * 12}
            )
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        url = f"{API}/{injury['id']}"
        assert (await other.get(API, headers=headers)).json() == []
        for method, path in [("GET", ""), ("PATCH", ""), ("DELETE", ""), ("GET", "/course")]:
            r = await other.request(method, url + path, headers=headers, json={})
            assert r.status_code == 404, (method, path)
        r = await other.post(f"{url}/check-ins", headers=headers, json={"pain": 1})
        assert r.status_code == 404
    assert (await client.get(API)).status_code == 401  # and a login is needed


async def test_deleting_one_deletes_its_check_ins(client, auth_headers):
    injury = await _create(client, auth_headers)
    await client.post(f"{API}/{injury['id']}/check-ins", headers=auth_headers, json={"pain": 1})
    await client.delete(f"{API}/{injury['id']}", headers=auth_headers)
    with sync_session() as s:
        assert s.exec(select(Injury)).all() == [] and s.exec(select(InjuryCheckIn)).all() == []


# --- The pages ------------------------------------------------------------------------


async def test_gui_add_check_in_end_and_delete(client):
    await signup(client)
    page = await client.get("/injuries")
    assert page.status_code == 200 and 'href="/injuries" aria-current="page"' in page.text
    r = await client.post(
        "/injuries",
        data={
            "name": "Shin splints",
            "body_part": "Shin",
            "started_on": _ago(3),
            "csrf": csrf(client),
        },
    )
    assert r.status_code == 303
    url = r.headers["location"].split("?")[0]
    assert r.headers["location"].endswith("?msg=injury_added")

    _activity(1, "Morning Run")
    r = await client.post(
        f"{url}/check-ins",
        data={
            "checked_on": _ago(1),
            "pain": "4",
            "feeling": "worse",
            "note": "",
            "csrf": csrf(client),
        },
    )
    assert r.headers["location"] == f"{url}?msg=check_in_added#course"
    page = (await client.get(url)).text
    assert "Shin · since 6 Dec 2026 (4 days so far)" in page
    assert re.search(r"pain 4/10</span>\s*<span class=\"tag\">worse", page)
    assert ">Morning Run</a>" in page  # the same day's activity, beside it

    home = (await client.get("/")).text
    assert "Current injuries" in home and "last check-in 8 Dec, pain 4" in home

    r = await client.post(f"{url}/over", data={"csrf": csrf(client)})
    assert r.headers["location"] == f"{url}?msg=injury_over"
    page = (await client.get(url)).text
    assert "over 9 Dec 2026 (4 days)" in page and "It&#39;s over today" not in page
    assert "Current injuries" not in (await client.get("/")).text

    check_in = re.search(r"/check-ins/([0-9a-f-]+)/delete", page)
    assert check_in
    r = await client.post(f"{url}/check-ins/{check_in[1]}/delete", data={"csrf": csrf(client)})
    assert r.headers["location"] == f"{url}?msg=check_in_deleted#course"

    r = await client.post(f"{url}/delete", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/injuries?msg=injury_deleted"
    assert (await client.get(url)).status_code == 404


async def test_gui_errors_keep_what_was_given(client):
    await signup(client)
    r = await client.post(
        "/injuries",
        data={"name": "Knee", "started_on": _ago(1), "ended_on": _ago(2), "note": "my note",
              "csrf": csrf(client)},
    )  # fmt: skip
    assert r.status_code == 400 and "over before it started" in r.text
    assert 'value="Knee"' in r.text and ">my note</textarea>" in r.text
    r = await client.post(
        "/injuries", data={"name": "Knee", "started_on": "soon", "csrf": csrf(client)}
    )
    assert r.status_code == 400 and "The start isn&#39;t a date" in r.text

    r = await client.post(
        "/injuries", data={"name": "Knee", "started_on": _ago(2), "csrf": csrf(client)}
    )
    url = r.headers["location"].split("?")[0]
    r = await client.post(
        f"{url}/check-ins", data={"checked_on": _ago(1), "note": " ", "csrf": csrf(client)}
    )
    assert r.status_code == 400 and "A check-in needs a pain score" in r.text
    r = await client.post(
        url,
        data={
            "name": "Bad knee",
            "started_on": _ago(2),
            "ended_on": _ago(-3),
            "csrf": csrf(client),
        },
    )
    assert r.status_code == 400 and "over after today" in r.text
    assert 'value="Bad knee"' in r.text
    with sync_session() as s:
        assert s.exec(select(Injury)).one().name == "Knee"  # unchanged

    r = await client.post(
        url, data={"name": "Bad knee", "started_on": _ago(2), "csrf": csrf(client)}
    )
    assert r.headers["location"] == f"{url}?msg=injury_saved"


async def test_gui_suggests_pausing_rotation_workouts(client):
    await signup(client)
    r = await client.post(
        "/injuries", data={"name": "Knee", "started_on": _ago(2), "csrf": csrf(client)}
    )
    url = r.headers["location"].split("?")[0]
    assert "pause them on the" not in (await client.get(url)).text  # no rotation
    data = {
        "workout": ["Planks & Abs", "Back & Bis"], "day": ["1", "2"], "csrf": csrf(client),
    }  # fmt: skip
    assert (await client.post("/rotation", data=data)).status_code == 303
    assert 'pause them on the <a href="/rotation#rules">' in (await client.get(url)).text


async def test_gui_needs_csrf_and_its_owner(client, app):
    await signup(client)
    r = await client.post("/injuries", data={"name": "Knee", "started_on": _ago(2)})
    assert r.status_code == 403
    r = await client.post(
        "/injuries", data={"name": "Knee", "started_on": _ago(2), "csrf": csrf(client)}
    )
    url = r.headers["location"].split("?")[0]
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        assert (await other.get(url)).status_code == 404
        r = await other.post(f"{url}/delete", data={"csrf": csrf(other)})
        assert r.status_code == 404


async def test_every_check_in_is_in_the_course_and_can_be_deleted(client):
    await signup(client)
    r = await client.post(
        "/injuries", data={"name": "Old knee", "started_on": _ago(500), "csrf": csrf(client)}
    )
    url = r.headers["location"].split("?")[0]
    for days_ago in (450, 1):
        r = await client.post(
            f"{url}/check-ins",
            data={"checked_on": _ago(days_ago), "pain": "3", "csrf": csrf(client)},
        )
        assert r.status_code == 303
    _activity(450, "Long ago run")  # more than a year back: not shown
    _activity(2, "Recent run")
    page = (await client.get(url)).text
    assert len(re.findall(r"/check-ins/[0-9a-f-]+/delete", page)) == 2  # both, deletable
    assert ">Recent run</a>" in page and "Long ago run" not in page
    assert "Activities are shown from 9 Dec 2025 (the last 366 days)" in page


async def test_the_note_follows_a_late_check_in(client):
    await signup(client)
    # Over after 11 days, more than a year ago; a check-in today moves the window to today.
    r = await client.post(
        "/injuries",
        data={"name": "Wrist", "started_on": _ago(400), "ended_on": _ago(390),
              "csrf": csrf(client)},
    )  # fmt: skip
    url = r.headers["location"].split("?")[0]
    assert "Activities are shown from" not in (await client.get(url)).text
    r = await client.post(f"{url}/check-ins", data={"pain": "1", "csrf": csrf(client)})
    assert r.status_code == 303
    assert "Activities are shown from 9 Dec 2025" in (await client.get(url)).text


async def test_side(client, auth_headers):
    injury = await _create(client, auth_headers, side="left")
    assert injury["side"] == "left"
    url = f"{API}/{injury['id']}"
    r = await client.patch(url, headers=auth_headers, json={"side": "both"})
    assert r.json()["side"] == "both"
    r = await client.patch(url, headers=auth_headers, json={"side": None})
    assert r.json()["side"] is None
    r = await client.patch(url, headers=auth_headers, json={"side": "up"})
    assert r.status_code == 422


@pytest.mark.parametrize(
    ("body_part", "side", "shown"),
    [
        ("Knee", "left", "Knee (left)"),
        ("ACL", "right", "ACL (right)"),  # as typed: never re-cased
        ("Knee", "", "Knee"),
        ("", "both", "Both sides"),
        ("", "left", "Left side"),
    ],
)
async def test_gui_shows_where_with_its_side(client, body_part, side, shown):
    await signup(client)
    r = await client.post(
        "/injuries",
        data={"name": "Runner's knee", "body_part": body_part, "side": side,
              "started_on": _ago(2), "csrf": csrf(client)},
    )  # fmt: skip
    url = r.headers["location"].split("?")[0]
    page = (await client.get(url)).text
    assert f"{shown} · since" in page
    if side:
        assert f'<option value="{side}" selected>' in page
    assert f"<td>{shown}</td>" in (await client.get("/injuries")).text
    assert f"· {shown}</span>" in (await client.get("/")).text
    # Saving the details without a side clears it.
    r = await client.post(
        url, data={"name": "Runner's knee", "body_part": body_part, "started_on": _ago(2),
                   "csrf": csrf(client)},
    )  # fmt: skip
    assert r.status_code == 303
    with sync_session() as s:
        assert s.exec(select(Injury)).one().side is None


def _named(days_ago: int, name: str, sport: str, preset: str | None = None) -> None:
    when = datetime.combine(TODAY - timedelta(days=days_ago), time(7), get_settings().timezone)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        s.add(
            StravaActivity(
                strava_id=next(_ids),
                user_id=user.id,
                name=name,
                preset_name=preset,
                sport_type=sport,
                start_date=when,
                raw={},
            )
        )
        s.commit()


async def test_course_filters_by_sport_and_preset(client, auth_headers):
    injury = await _create(client, auth_headers, started_on=_ago(5))
    url = f"{API}/{injury['id']}"
    await client.post(
        f"{url}/check-ins", headers=auth_headers, json={"pain": 4, "checked_on": _ago(3)}
    )
    _named(4, "Morning Run", "Run")
    _named(2, "Strava name", "Workout", preset="Leg Day")  # renamed with the preset
    _named(1, "  leg   day ", "Workout")  # named like it
    _named(1, "Back & Bis", "Workout")

    def names(days):
        return [[a["name"] for a in d["activities"]] for d in days]

    days = (await client.get(f"{url}/course?sport_type=Run", headers=auth_headers)).json()
    assert [d["date"] for d in days] == [_ago(3), _ago(4)]  # the check-in's day stays
    assert names(days) == [[], ["Morning Run"]]
    days = (await client.get(f"{url}/course?preset=Leg Day", headers=auth_headers)).json()
    assert names(days) == [["  leg   day "], ["Strava name"], []]
    r = await client.get(f"{url}/course?sport_type=Run&sport_type=Workout", headers=auth_headers)
    assert sum(len(d["activities"]) for d in r.json()) == 4


async def test_gui_course_filters(client):
    await signup(client)
    r = await client.post(
        "/injuries", data={"name": "Knee", "started_on": _ago(5), "csrf": csrf(client)}
    )
    url = r.headers["location"].split("?")[0]
    _named(4, "Morning Run", "Run")
    _named(2, "Leg Day", "Workout")
    page = (await client.get(url)).text
    assert '<option value="Run" >Run (1)</option>' in page
    assert '<option value="Leg Day" >Leg Day</option>' in page  # a default preset
    assert ">Morning Run</a>" in page and ">Leg Day</a>" in page
    assert 'disabled" aria-disabled="true" title="No filters are set">Clear filters</span>' in page
    page = (await client.get(f"{url}?sport=Run")).text
    assert '<option value="Run" selected>' in page
    assert ">Morning Run</a>" in page and ">Leg Day</a>" not in page
    assert "Only the activities that match are shown" in page
    assert f'<a class="button small secondary" href="{url}#course">Clear filters</a>' in page
    page = (await client.get(f"{url}?preset=Leg+Day")).text
    assert ">Leg Day</a>" in page and ">Morning Run</a>" not in page


async def test_gui_filter_matching_nothing_says_so(client):
    await signup(client)
    r = await client.post(
        "/injuries", data={"name": "Knee", "started_on": _ago(5), "csrf": csrf(client)}
    )
    url = r.headers["location"].split("?")[0]
    _named(2, "Morning Run", "Run")  # no check-ins, one run
    page = (await client.get(f"{url}?preset=Leg+Day")).text
    assert "No activities match these filters, and there are no check-ins yet." in page
    assert "since it started yet" not in page
    assert "since it started yet" not in (await client.get(url)).text  # the run is listed
    r = await client.post(
        "/injuries", data={"name": "Wrist", "started_on": _ago(1), "csrf": csrf(client)}
    )
    empty = r.headers["location"].split("?")[0]
    _named(3, "Old ride", "Ride")  # before it started
    assert "No check-ins or activities since it started yet." in (await client.get(empty)).text


# --- client_id: retries don't store duplicates (issue #60) --------------------------------

CLIENT_ID = "3F2504E0-4F89-41D3-9A0C-0305E82C3301"


def _counts() -> tuple[int, int]:
    with sync_session() as s:
        return len(s.exec(select(Injury)).all()), len(s.exec(select(InjuryCheckIn)).all())


async def test_a_retried_injury_returns_the_first(client, auth_headers):
    first = await _create(client, auth_headers, client_id=CLIENT_ID)
    assert first["client_id"] == CLIENT_ID
    # Sent again (its answer was lost): the same one, 200, nothing stored, even if the rest
    # differs (it's the same injury to the client).
    body = {"name": "Something else", "started_on": _ago(2), "client_id": CLIENT_ID}
    again = await client.post(API, headers=auth_headers, json=body)
    assert again.status_code == 200 and again.json() == first
    assert _counts() == (1, 0)
    listed = (await client.get(API, headers=auth_headers)).json()
    assert [i["client_id"] for i in listed] == [CLIENT_ID]
    # Without one, or with another, each is new.
    await _create(client, auth_headers)
    await _create(client, auth_headers, client_id="other")
    assert _counts() == (3, 0)


async def test_a_retried_check_in_returns_the_first(client, auth_headers):
    injury = await _create(client, auth_headers)
    other = await _create(client, auth_headers, name="Shin splints")
    url = f"{API}/{injury['id']}/check-ins"
    r = await client.post(url, headers=auth_headers, json={"pain": 4, "client_id": CLIENT_ID})
    assert r.status_code == 201 and r.json()["client_id"] == CLIENT_ID
    first = r.json()
    again = await client.post(url, headers=auth_headers, json={"pain": 9, "client_id": CLIENT_ID})
    assert again.status_code == 200 and again.json() == first
    detail = (await client.get(f"{API}/{injury['id']}", headers=auth_headers)).json()
    assert [c["client_id"] for c in detail["check_ins"]] == [CLIENT_ID]
    assert detail["last_check_in"]["client_id"] == CLIENT_ID
    # Per injury: the same id on another injury is another check-in.
    r = await client.post(
        f"{API}/{other['id']}/check-ins",
        headers=auth_headers,
        json={"pain": 2, "client_id": CLIENT_ID},
    )
    assert r.status_code == 201
    assert _counts() == (2, 2)


async def test_a_retry_isnt_refused_by_what_changed_since(client, auth_headers, monkeypatch):
    """The first one is found before anything is checked: a retry gets it back even once the
    user is at the limit, or the dates it gave are no longer allowed."""
    injury = await _create(client, auth_headers, client_id=CLIENT_ID)
    url = f"{API}/{injury['id']}/check-ins"
    r = await client.post(url, headers=auth_headers, json={"pain": 1, "client_id": CLIENT_ID})
    assert r.status_code == 201
    monkeypatch.setattr(injuries, "MAX_PER_USER", 1)
    monkeypatch.setattr(injuries, "MAX_CHECK_INS", 1)
    body = {"name": "x", "started_on": _ago(-5), "client_id": CLIENT_ID}  # in the future
    assert (await client.post(API, headers=auth_headers, json=body)).status_code == 200
    body = {"pain": 1, "checked_on": _ago(-5), "client_id": CLIENT_ID}
    assert (await client.post(url, headers=auth_headers, json=body)).status_code == 200
    r = await client.post(API, headers=auth_headers, json={**body, "client_id": "new"})
    assert r.status_code == 422
    r = await client.post(url, headers=auth_headers, json={"pain": 1, "client_id": "new"})
    assert r.status_code == 422 and "already has 1" in r.text


def _missing_once(monkeypatch, name: str) -> None:
    """The other copy hasn't committed when this one first looks."""
    real = getattr(injuries, name)
    missed: list[bool] = []

    async def not_yet(*args, **kwargs):
        if not missed:
            missed.append(True)
            return None
        return await real(*args, **kwargs)

    monkeypatch.setattr(injuries, name, not_yet)


@pytest.mark.parametrize("at_the_limit", [False, True])
async def test_two_copies_of_an_injury_at_once_store_one(
    client, auth_headers, monkeypatch, at_the_limit
):
    first = await _create(client, auth_headers, client_id=CLIENT_ID)
    if at_the_limit:
        monkeypatch.setattr(injuries, "MAX_PER_USER", 1)  # the first copy fills it
    _missing_once(monkeypatch, "_injury_by_client_id")
    body = {"name": "Sprained ankle", "started_on": _ago(10), "client_id": CLIENT_ID}
    again = await client.post(API, headers=auth_headers, json=body)
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    assert _counts() == (1, 0)


@pytest.mark.parametrize("at_the_limit", [False, True])
async def test_two_copies_of_a_check_in_at_once_store_one(
    client, auth_headers, monkeypatch, at_the_limit
):
    injury = await _create(client, auth_headers)
    url = f"{API}/{injury['id']}/check-ins"
    body = {"pain": 3, "client_id": CLIENT_ID}
    first = (await client.post(url, headers=auth_headers, json=body)).json()
    if at_the_limit:
        monkeypatch.setattr(injuries, "MAX_CHECK_INS", 1)
    _missing_once(monkeypatch, "_check_in_by_client_id")
    again = await client.post(url, headers=auth_headers, json=body)
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    assert _counts() == (1, 1)


async def test_client_ids_are_per_user(client, auth_headers, app):
    await _create(client, auth_headers, client_id=CLIENT_ID)
    async with await other_client(app) as other:
        await other.post(
            "/api/v1/auth/register", json={"email": "other@example.com", "password": "x" * 12}
        )
        token = (
            await other.post(
                "/api/v1/auth/login", data={"username": "other@example.com", "password": "x" * 12}
            )
        ).json()["access_token"]
        theirs = {"Authorization": f"Bearer {token}"}
        body = {"name": "Theirs", "started_on": _ago(1), "client_id": CLIENT_ID}
        r = await other.post(API, headers=theirs, json=body)
        assert r.status_code == 201 and r.json()["name"] == "Theirs"
    assert _counts() == (2, 0)


@pytest.mark.parametrize("client_id", ["", "x" * 101])
async def test_client_ids_must_fit(client, auth_headers, client_id):
    body = {"name": "x", "started_on": _ago(1), "client_id": client_id}
    assert (await client.post(API, headers=auth_headers, json=body)).status_code == 422
    injury = await _create(client, auth_headers)
    r = await client.post(
        f"{API}/{injury['id']}/check-ins",
        headers=auth_headers,
        json={"pain": 1, "client_id": client_id},
    )
    assert r.status_code == 422
