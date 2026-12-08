"""Choosing the activity lists' columns: GUI picker, API preference, rendering."""

import re
from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.models.user import DEFAULT_ACTIVITY_COLUMNS, activity_columns
from app.services import strava
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"


# Wednesday: "Tempo" (Tuesday) is in the same week whether weeks start on Monday or Sunday.
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


def at(day: date, hour: int = 9) -> dict[str, str]:
    """An activity's start fields for a fixed day (tests run in UTC)."""
    start = datetime.combine(day, time(hour), UTC)
    return {
        "start_date": start.isoformat(),
        "start_date_local": start.replace(tzinfo=None).isoformat(),
    }


@pytest.fixture(autouse=True)
def _wednesday(clock) -> None:
    clock(NOW)


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(
                2,
                name="Tempo",
                gear_id="g1",
                kudos_count=4,
                device_name="Watch",
                **at(date(2026, 12, 8)),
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


@pytest.mark.parametrize(
    ("today", "week_start", "yesterday_on_home"),
    [
        (date(2026, 12, 9), "monday", True),  # Wednesday: mid-week
        (date(2026, 12, 7), "monday", False),  # Monday, the first day: Sunday was last week
        (date(2026, 12, 7), "sunday", True),  # Monday, the second day
        (date(2026, 12, 6), "sunday", False),  # Sunday, the first day: Saturday was last week
        (date(2026, 12, 6), "monday", True),  # Sunday, the last day
    ],
)
async def test_todays_activities_are_marked(
    client, fake, clock, today, week_start, yesterday_on_home
):
    clock(datetime.combine(today, time(20), UTC))
    fake.activities = [
        make_activity(5, name="Today's run", **at(today, hour=7)),
        make_activity(6, name="Yesterday's run", **at(today - timedelta(days=1), hour=18)),
    ]
    await signup(client)
    await link_strava(client)
    await client.post(
        "/settings/preferences", data={"week_start": week_start, "csrf": csrf(client)}
    )

    def rows(page: str) -> dict[str, str]:
        body = page.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        return {
            name: row
            for row in body.split("<tr")[1:]
            for name in ("Today&#39;s run", "Yesterday&#39;s run")
            if name in row
        }

    listed = rows((await client.get("/activities")).text)
    home = rows((await client.get("/")).text)
    for page in (listed, home):
        assert page["Today&#39;s run"].startswith(' class="today">')
        assert '<span class="visually-hidden"> (today)</span>' in page["Today&#39;s run"]
    assert ("Yesterday&#39;s run" in home) is yesterday_on_home
    for page in (listed, home):
        if "Yesterday&#39;s run" in page:
            assert not page["Yesterday&#39;s run"].startswith(' class="today"')
            assert "(today)" not in page["Yesterday&#39;s run"]
