"""Choosing the activity lists' columns: GUI picker, API preference, rendering."""

import re

import pytest

from app.models.user import DEFAULT_ACTIVITY_COLUMNS, activity_columns
from app.services import strava
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(
                2, days_ago=1, name="Tempo", gear_id="g1", kudos_count=4, device_name="Watch"
            )
        ]
    )
    f.gear["g1"] = make_gear("g1")
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


def _headings(page: str) -> list[str]:
    head = page.split("<thead>", 1)[1].split("</thead>", 1)[0]
    return [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th[^>]*>(.*?)</th>", head)]


def test_stored_columns_fall_back_to_defaults():
    assert activity_columns(None) == list(DEFAULT_ACTIVITY_COLUMNS)
    assert activity_columns([]) == list(DEFAULT_ACTIVITY_COLUMNS)
    assert activity_columns(["gone"]) == list(DEFAULT_ACTIVITY_COLUMNS)  # removed since
    assert activity_columns(["kudos", "gone", "date", "kudos"]) == ["kudos", "date"]


async def test_default_columns_then_picked_ones(linked):
    page = (await linked.get("/activities")).text
    assert _headings(page) == [
        "Date", "Name", "Sport", "Distance", "Time", "Pace / speed", "Elevation", "Actions",
    ]  # fmt: skip
    assert 'id="columns"' in page

    next_url = "/activities?sport=Run&page=1"
    r = await linked.post(
        "/activities/columns",
        data={"csrf": csrf(linked), "column": ["kudos", "gear", "date"], "next": next_url},
    )
    assert (r.status_code, r.headers["location"]) == (303, next_url + "&msg=columns_saved")
    page = (await linked.get("/activities")).text
    # Date leads only when chosen first; the name and actions are always there.
    assert _headings(page) == ["Name", "Kudos", "Gear", "Date", "Actions"]
    assert '<a href="/gear/g1">Shoe g1</a>' in page
    assert "Pace / speed" not in page.split("<tbody>", 1)[1]
    # The picker lists the chosen columns first, in order, checked.
    picker = page.split('id="columns"', 1)[1].split("</form>", 1)[0]
    values = re.findall(r'name="column" value="([a-z_]+)"( checked)?', picker)
    assert values[:4] == [("kudos", " checked"), ("gear", " checked"), ("date", " checked"),
                          ("sport", "")]  # fmt: skip

    # The home page's week list follows the same choice.
    assert _headings((await linked.get("/")).text)[:3] == ["Name", "Kudos", "Gear"]

    r = await linked.post("/activities/columns", data={"csrf": csrf(linked), "reset": "true"})
    assert r.headers["location"] == "/activities?msg=columns_saved"
    assert _headings((await linked.get("/activities")).text)[0] == "Date"


async def test_columns_picker_needs_csrf_and_known_columns(linked):
    r = await linked.post("/activities/columns", data={"column": ["kudos"]})
    assert r.status_code == 403
    r = await linked.post("/activities/columns", data={"csrf": csrf(linked), "column": ["nope"]})
    assert r.status_code == 422


async def test_columns_through_the_api(client, auth_headers):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert me["activity_columns"] == [c.value for c in DEFAULT_ACTIVITY_COLUMNS]

    r = await client.patch(
        f"{API}/users/me/preferences",
        json={"activity_columns": ["device", "device", "calories"]},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["activity_columns"] == ["device", "calories"]
    # Other preferences leave them alone; [] restores the defaults.
    r = await client.patch(
        f"{API}/users/me/preferences", json={"units": "imperial"}, headers=auth_headers
    )
    assert r.json()["activity_columns"] == ["device", "calories"]
    r = await client.patch(
        f"{API}/users/me/preferences", json={"activity_columns": []}, headers=auth_headers
    )
    assert r.json()["activity_columns"] == [c.value for c in DEFAULT_ACTIVITY_COLUMNS]

    r = await client.patch(
        f"{API}/users/me/preferences", json={"activity_columns": ["nope"]}, headers=auth_headers
    )
    assert r.status_code == 422


async def test_todays_activities_are_marked(client, fake):
    fake.activities.append(make_activity(5, days_ago=0, name="Today's run"))
    await signup(client)
    await link_strava(client)
    for url in ("/activities", "/"):
        rows = (await client.get(url)).text.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        today, other = (
            [r for r in rows.split("<tr")[1:] if "Today&#39;s run" in r],
            [r for r in rows.split("<tr")[1:] if "Tempo" in r],
        )
        assert today[0].startswith(' class="today">')
        assert '<span class="visually-hidden"> (today)</span>' in today[0]
        assert not other[0].startswith(' class="today"') and "(today)" not in other[0]
