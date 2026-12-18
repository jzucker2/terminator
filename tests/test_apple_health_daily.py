"""Apple Health daily totals: uploads (a value per kind and day, replaced when sent again),
units and refusals, walking steps worked out, the API's days, deleting a day, the step goal,
the Measurements page's card, and that everything stays its owner's."""

import re
from datetime import UTC, date, datetime

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import AppleHealthDaily, User
from app.models.apple_health import DAILY_KINDS, DailyKind
from app.web import charts
from tests.test_apple_health import _key
from tests.test_web import csrf, other_client, signup

API = "/api/v1/apple-health"
NOW = datetime(2026, 12, 12, 15, tzinfo=UTC)
TODAY = date(2026, 12, 12)


@pytest.fixture(autouse=True)
def _fixed_time(clock) -> None:
    clock(NOW.astimezone(get_settings().timezone))


def _total(type: str, day: str, value: float, **extra) -> dict:
    return {"type": type, "date": day, "value": value, **extra}


async def _upload(client, headers, daily, status: int = 200) -> dict:
    r = await client.post(f"{API}/samples", headers=headers, json={"daily": daily})
    assert r.status_code == status, r.text
    return r.json()


def _rows() -> dict[tuple[str, date], float]:
    with sync_session() as s:
        return {(r.kind, r.day): r.value for r in s.exec(select(AppleHealthDaily))}


async def test_totals_are_stored_converted_and_replaced(client, auth_headers):
    body = await _upload(
        client,
        auth_headers,
        [
            _total("steps", "2026-12-11", 12840),
            _total("HKQuantityTypeIdentifierDistanceWalkingRunning", "2026-12-11", 9.8, unit="km"),
            _total("active_energy", "2026-12-11", 418.4, unit="kJ"),
            _total("flights_climbed", "2026-12-11", 6),
        ],
    )
    assert body["daily"] == {"stored": 4, "updated": 0, "unchanged": 0, "refused": []}
    assert body["stored"] == 0  # no samples
    rows = _rows()
    assert rows[("walking_running_distance", date(2026, 12, 11))] == pytest.approx(9800)
    assert rows[("active_energy", date(2026, 12, 11))] == pytest.approx(100)

    # Later that day: the day's total replaces itself; the same value is unchanged.
    body = await _upload(
        client,
        auth_headers,
        [_total("steps", "2026-12-11", 13100), _total("flights_climbed", "2026-12-11", 6)],
    )
    assert body["daily"] == {"stored": 0, "updated": 1, "unchanged": 1, "refused": []}
    assert _rows()[("steps", date(2026, 12, 11))] == 13100
    assert len(_rows()) == 4


async def test_bad_totals_are_refused_one_by_one(client, auth_headers):
    body = await _upload(
        client,
        auth_headers,
        [
            _total("steps", "2026-12-10", 8000),
            _total("HKQuantityTypeIdentifierBodyMass", "2026-12-10", 70),  # not a daily kind
            _total("steps", "2026-12-10", -5),
            _total("steps", "2026-12-10", 400_000),
            _total("walking_running_distance", "2026-12-10", 3, unit="kg"),
            _total("steps", "2026-12-14", 10),  # more than a day ahead
            _total("steps", "1989-12-31", 10),
        ],
    )
    refused = body["daily"]["refused"]
    assert [r["index"] for r in refused] == [1, 2, 3, 4, 5, 6]
    assert "Unknown type" in refused[0]["error"]
    assert "can't be in 'kg'" in refused[3]["error"]
    assert _rows() == {("steps", date(2026, 12, 10)): 8000}
    # NaN never reaches validation's echo (it isn't JSON).
    r = await client.post(
        f"{API}/samples",
        headers={**auth_headers, "Content-Type": "application/json"},
        content=b'{"daily": [{"type": "steps", "date": "2026-12-10", "value": NaN}]}',
    )
    assert r.status_code == 200 and "must be a number" in r.json()["daily"]["refused"][0]["error"]


async def test_days_work_out_walking_steps(client, auth_headers):
    await _upload(
        client,
        auth_headers,
        [
            _total("steps", "2026-12-11", 12000),
            _total("running_steps", "2026-12-11", 5000),
            _total("steps", "2026-12-10", 7000),  # no running steps sent: walking unknown
            _total("running_steps", "2026-12-09", 3000),
            _total("steps", "2026-12-09", 2500),  # fewer than running (a late sync): 0, not less
        ],
    )
    days = (await client.get(f"{API}/daily", headers=auth_headers)).json()
    assert [(d["day"], d["steps"], d["running_steps"], d["walking_steps"]) for d in days] == [
        ("2026-12-11", 12000, 5000, 7000),
        ("2026-12-10", 7000, None, None),
        ("2026-12-09", 2500, 3000, 0),
    ]
    assert days[0]["flights_climbed"] is None
    r = await client.get(
        f"{API}/daily", headers=auth_headers, params={"since": "2026-12-10", "until": "2026-12-10"}
    )
    assert [d["day"] for d in r.json()] == ["2026-12-10"]


async def test_deleting_a_day(client, auth_headers):
    await _upload(
        client,
        auth_headers,
        [_total("steps", "2026-12-11", 100), _total("flights_climbed", "2026-12-11", 2)],
    )
    assert (await client.delete(f"{API}/daily/2026-12-11", headers=auth_headers)).status_code == 204
    assert _rows() == {}
    assert (await client.delete(f"{API}/daily/2026-12-11", headers=auth_headers)).status_code == 404


async def test_an_apple_health_key_sends_totals_but_cant_read_them(client, auth_headers):
    key = {"Authorization": f"Bearer {_key()}"}
    body = await _upload(client, key, [_total("steps", "2026-12-11", 100)])
    assert body["daily"]["stored"] == 1
    assert (await client.get(f"{API}/daily", headers=key)).status_code == 401


async def test_daily_kinds(client, auth_headers):
    kinds = (await client.get(f"{API}/daily/kinds", headers=auth_headers)).json()
    assert [k["kind"] for k in kinds] == [k.value for k in DAILY_KINDS]
    running = next(k for k in kinds if k["kind"] == "running_steps")
    assert running["healthkit"] is None and running["unit"] == "count"
    distance = next(k for k in kinds if k["kind"] == "walking_running_distance")
    assert distance["unit"] == "m" and "mi" in distance["units"]


async def test_totals_stay_their_owners(app, client, auth_headers):
    await _upload(client, auth_headers, [_total("steps", "2026-12-11", 100)])
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        r = await other.post(
            "/api/v1/auth/login",
            data={"username": "other@example.com", "password": "hunter2hunter2"},
        )
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        assert (await other.get(f"{API}/daily", headers=headers)).json() == []
        assert (await other.delete(f"{API}/daily/2026-12-11", headers=headers)).status_code == 404
        r = await other.post("/measurements/daily/2026-12-11/delete", data={"csrf": csrf(other)})
        assert r.status_code == 303
    assert len(_rows()) == 1


def test_every_kind_has_a_unit_and_a_ceiling():
    for kind, info in DAILY_KINDS.items():
        assert info.high > 0, kind
    assert DAILY_KINDS[DailyKind.running_steps].healthkit is None


# --- The page and the goal ----------------------------------------------------------------


async def _page_user(client) -> dict[str, str]:
    await signup(client)
    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": "hunter2hunter2"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_the_card_charts_lists_and_deletes(client):
    headers = await _page_user(client)
    page = (await client.get("/measurements")).text
    assert 'id="daily"' in page and "No steps in the last 30 days" in page
    await _upload(
        client,
        headers,
        [
            _total("steps", "2026-12-12", 11000),
            _total("running_steps", "2026-12-12", 4000),
            _total("steps", "2026-12-11", 6000),
            _total("running_steps", "2026-12-11", 0),
            _total("walking_running_distance", "2026-12-12", 8046.72),
        ],
    )
    page = (await client.get("/measurements")).text
    assert 'class="chart daily-chart"' in page
    assert "11,000" in page and "7,000" in page  # steps, and walking worked out
    assert '<line class="goal"' not in page  # no goal yet
    r = await client.get("/measurements", params={"daily": "walking_steps", "daily_days": 90})
    assert "Walking steps are your steps less your running steps" in r.text
    assert "<title>12 Dec 2026: 7,000</title>" in r.text

    # Imperial users see miles.
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.units = "imperial"
        s.add(user)
        s.commit()
    page = (await client.get("/measurements")).text
    assert "5.0 mi" in page

    r = await client.post("/measurements/daily/2026-12-11/delete", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/measurements?msg=day_deleted#daily"
    assert {day for _, day in _rows()} == {date(2026, 12, 12)}


async def test_the_step_goal(client):
    headers = await _page_user(client)
    await _upload(
        client,
        headers,
        [_total("steps", "2026-12-12", 11000), _total("steps", "2026-12-11", 6000)],
    )
    r = await client.post(
        "/settings/preferences", data={"daily_step_goal": "10,000", "csrf": csrf(client)}
    )
    assert r.headers["location"] == "/settings?msg=preferences_saved#preferences"
    page = (await client.get("/measurements")).text
    assert '<line class="goal"' in page and "Goal 10,000" in page
    assert "1 of 2 days" in page
    # A goal above every day sits at the top, its label under the line, inside the chart.
    await client.post(
        "/settings/preferences", data={"daily_step_goal": "20000", "csrf": csrf(client)}
    )
    page = (await client.get("/measurements")).text
    assert 'y1="8.0" y2="8.0"/>' in page and 'y="24.0" text-anchor="end">Goal 20,000' in page
    await client.post(
        "/settings/preferences", data={"daily_step_goal": "10000", "csrf": csrf(client)}
    )
    # Other series have no goal line.
    page = (await client.get("/measurements", params={"daily": "running_steps"})).text
    assert '<line class="goal"' not in page

    for bad in ("lots", "100001", "-1"):
        r = await client.post(
            "/settings/preferences", data={"daily_step_goal": bad, "csrf": csrf(client)}
        )
        assert r.headers["location"] == "/settings?msg=step_goal_invalid#preferences"
    # Blank removes it, and saving other preferences without the field keeps it.
    await client.post(
        "/settings/preferences",
        data={"daily_step_goal": "", "step_goal_shown": "1", "csrf": csrf(client)},
    )
    with sync_session() as s:
        assert s.exec(select(User)).one().daily_step_goal is None

    r = await client.patch(
        "/api/v1/users/me/preferences", json={"daily_step_goal": 8000}, headers=headers
    )
    assert r.status_code < 300, r.text
    await client.post("/settings/preferences", data={"units": "metric", "csrf": csrf(client)})
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    assert me["daily_step_goal"] == 8000
    await client.patch("/api/v1/users/me/preferences", json={"daily_step_goal": 0}, headers=headers)
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    assert me["daily_step_goal"] is None


def test_the_goal_line_sits_on_the_scale():
    points = [(date(2026, 12, 11), 5000.0), (date(2026, 12, 12), 7500.0)]
    chart = charts.bar_chart(points, "day", lambda v: f"{v:,.0f}", goal=10_000)
    assert chart is not None
    assert chart.max_label == "10,000"  # the scale reaches the goal
    assert chart.goal_y == pytest.approx(8)  # at the top
    assert chart.bars[1].y > chart.goal_y
    assert charts.bar_chart(points, "day", str).goal_y is None


async def test_km_and_mi_are_for_daily_distance_only(client, auth_headers):
    kinds = (await client.get(f"{API}/kinds", headers=auth_headers)).json()
    for kind in kinds:
        assert "km" not in kind["units"] and "mi" not in kind["units"], kind["kind"]
    r = await client.post(
        f"{API}/samples",
        headers=auth_headers,
        json={
            "samples": [
                {
                    "id": "0b8f8e5e-6f0a-4b55-9a51-2f3d1d7b1c01",
                    "type": "height",
                    "value": 0.0018,
                    "unit": "km",
                    "date": "2026-12-11T08:00:00Z",
                }
            ],
            "daily": [_total("walking_running_distance", "2026-12-11", 2, unit="mi")],
        },
    )
    body = r.json()
    assert "can't be in 'km'" in body["refused"][0]["error"]
    assert body["daily"]["stored"] == 1


async def test_the_card_shows_a_phone_day_ahead_of_the_server(client):
    # 15:00 UTC on the 12th; a phone east of the date line is already on the 13th.
    headers = await _page_user(client)
    await _upload(
        client,
        headers,
        [_total("steps", "2026-12-13", 900), _total("steps", "2026-12-12", 8000)],
    )
    page = (await client.get("/measurements")).text
    assert "Sun 13 Dec 2026" in page and "Sat 12 Dec 2026" in page
    assert "<title>13 Dec 2026: 900</title>" in page
    assert "8,900" in page  # this week has both days
    assert "apple-health/#today-and-this-week" in page  # why, in the docs


async def test_the_goal_field_takes_any_whole_number(client):
    await _page_user(client)
    page = (await client.get("/settings")).text
    assert 'name="daily_step_goal" min="0" max="100000" step="1"' in page


async def test_a_day_without_a_total_isnt_charted_as_zero(client):
    headers = await _page_user(client)
    await _upload(
        client,
        headers,
        [
            _total("steps", "2026-12-12", 9000),
            _total("running_steps", "2026-12-12", 0),  # a real 0
            _total("steps", "2026-12-11", 5000),  # no running steps: walking unknown
        ],
    )
    r = await client.get("/measurements", params={"daily": "walking_steps"})
    assert "<title>12 Dec 2026: 9,000</title>" in r.text
    assert "<title>11 Dec 2026: nothing recorded</title>" in r.text
    assert "<title>10 Dec 2026: nothing recorded</title>" in r.text  # no row at all
    r = await client.get("/measurements", params={"daily": "running_steps"})
    assert "<title>12 Dec 2026: 0</title>" in r.text
    assert "<title>11 Dec 2026: nothing recorded</title>" in r.text


def test_a_chart_of_nothing_but_gaps_still_has_a_scale():
    chart = charts.bar_chart([(date(2026, 12, 11), None)], "day", str, goal=None)
    assert chart is not None and chart.bars[0].height == 0


# --- Steps on Home -------------------------------------------------------------------------


async def test_home_shows_the_weeks_steps(client):
    # Saturday 12 Dec 2026; the week (from Monday) is 7 to 13 Dec.
    headers = await _page_user(client)
    page = (await client.get("/")).text
    assert "steps-card" not in page  # nothing sent yet
    await _upload(
        client,
        headers,
        [
            _total("steps", "2026-12-12", 11000),
            _total("steps", "2026-12-08", 5000),
            _total("steps", "2026-12-06", 99999),  # the week before: not this week's
        ],
    )
    await client.post(
        "/settings/preferences", data={"daily_step_goal": "10000", "csrf": csrf(client)}
    )
    page = (await client.get("/")).text
    assert "steps-card" in page
    assert "<dt>Today</dt><dd>11,000</dd>" in page
    assert "<dt>This week</dt><dd>16,000</dd>" in page
    assert "<dt>Daily average</dt><dd>8,000</dd>" in page
    assert "1 of 2 days" in page
    assert '<li class="today"><span class="muted">Sat</span> 11,000' in page
    assert "goal met" in page

    # The week before (htmx paging too): its own steps, and no "Today".
    r = await client.get("/", params={"week": "2026-12-01"}, headers={"HX-Request": "true"})
    assert "<dt>That week</dt><dd>99,999</dd>" in r.text and "<dt>Today</dt>" not in r.text
    # A week with none: no card.
    r = await client.get("/", params={"week": "2026-11-01"})
    assert "steps-card" not in r.text


async def test_a_week_of_zero_steps_has_no_card(client):
    headers = await _page_user(client)
    await _upload(client, headers, [_total("steps", "2026-12-12", 0)])
    assert "steps-card" not in (await client.get("/")).text


async def test_steps_on_home_can_be_turned_off(client):
    headers = await _page_user(client)
    await _upload(client, headers, [_total("steps", "2026-12-12", 4000)])
    page = (await client.get("/integrations")).text
    assert 'name="show_steps_on_home" value="true" checked' in page
    assert "daily totals (steps" in page  # the card says what Apple Health sends now
    r = await client.post("/integrations/apple-health/home", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/integrations?msg=steps_home_saved#apple-health"
    assert "steps-card" not in (await client.get("/")).text
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    assert me["show_steps_on_home"] is False
    r = await client.patch(
        "/api/v1/users/me/preferences", json={"show_steps_on_home": True}, headers=headers
    )
    assert r.status_code == 200 and r.json()["show_steps_on_home"] is True
    assert "steps-card" in (await client.get("/")).text


async def test_today_shows_when_the_phone_is_already_in_next_week(client):
    # Weeks from Sunday: Home's is Sun 6 to Sat 12 Dec (the server's), and a phone east of the
    # date line is on Sunday 13, the next week, which Home doesn't open yet.
    headers = await _page_user(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.week_start = "sunday"
        s.add(user)
        s.commit()
    await _upload(
        client, headers, [_total("steps", "2026-12-13", 900), _total("steps", "2026-12-12", 7000)]
    )
    page = (await client.get("/")).text
    assert "<dt>Today</dt><dd>900</dd>" in page
    assert "<dt>This week</dt><dd>7,000</dd>" in page  # the 13th isn't this week's
    # Only today's steps so far: the card still shows them.
    await client.delete(f"{API}/daily/2026-12-12", headers=headers)
    page = (await client.get("/")).text
    assert "<dt>Today</dt><dd>900</dd>" in page
    # An earlier week never shows "Today".
    r = await client.get("/", params={"week": "2026-11-29"})
    assert "steps-card" not in r.text


# --- One rule for "Today" and "This week" ----------------------------------------------------


def _figure(page: str, name: str) -> str:
    found = re.search(rf"<dt>{name}</dt><dd>(.*?)</dd>", page)
    assert found, name
    return found.group(1)


def _note(page: str) -> str:
    found = re.search(r'<p class="hint muted step-days-note".*?</p>', page, re.S)
    assert found
    return found.group(0)


@pytest.mark.parametrize(
    ("week_start", "this_week", "from_day"),
    [
        # The server's week is Mon 7 to Sun 13: the phone's today (13) is in it.
        ("monday", "6,800", "Mon 7 Dec"),
        # The server's week is Sun 6 to Sat 12: the phone's today (Sun 13) is after it, so it
        # isn't counted (the phone has started its next week; the server hasn't).
        ("sunday", "7,000", "Sun 6 Dec"),
    ],
)
async def test_home_and_measurements_count_today_and_this_week_alike(
    client, week_start, this_week, from_day
):
    """apple_health.StepDays: Today is the phone's day, This week the server's week, on both
    pages (docs: apple-health.md, "Today and this week")."""
    headers = await _page_user(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.week_start = week_start
        s.add(user)
        s.commit()
    await _upload(
        client,
        headers,
        [
            _total("steps", "2026-12-06", 1000),
            _total("steps", "2026-12-07", 2000),
            _total("steps", "2026-12-12", 4000),
            _total("steps", "2026-12-13", 800),  # the phone's today, the server's tomorrow
        ],
    )
    home = (await client.get("/")).text
    measurements = (await client.get("/measurements")).text
    assert _figure(home, "This week") == _figure(measurements, "This week") == this_week
    assert _note(home) == _note(measurements)
    note = _note(home)
    assert "Today: your phone's day (Sun 13 Dec)" in note
    assert f"This week: the server's, from {from_day} ({get_settings().timezone})" in note
    assert "apple-health/#today-and-this-week" in note and "title=" in note
    assert _figure(home, "Today") == "800"
    assert "<title>13 Dec 2026: 800</title>" in measurements  # the chart ends on Today


async def test_a_phone_behind_the_server_keeps_the_servers_today(client, clock):
    """The server can't tell a phone is behind it (docs: "Today and this week"): just after the
    server's midnight, a phone still on the server's yesterday has its steps there, and "Today"
    stays the server's day, with nothing yet, on both pages alike."""
    clock(datetime(2026, 12, 13, 0, 30, tzinfo=get_settings().timezone))  # Sun 13, 00:30
    headers = await _page_user(client)
    await _upload(
        client,
        headers,
        [_total("steps", "2026-12-07", 2000), _total("steps", "2026-12-12", 4000)],
    )
    home = (await client.get("/")).text
    measurements = (await client.get("/measurements")).text
    assert _note(home) == _note(measurements)
    assert "Today: your phone's day (Sun 13 Dec)" in _note(home)
    assert "<dt>Today</dt>" not in home  # no steps yet on the server's Sunday
    # Monday weeks: Mon 7 to Sun 13, holding the phone's Saturday.
    assert _figure(home, "This week") == _figure(measurements, "This week") == "6,000"


async def test_with_a_time_zone_of_your_own_today_and_this_week_are_yours(client, clock):
    """The phone behind the server, as above, but with the user's own time zone set: Today is
    their day (Saturday, with its steps), not the server's Sunday, on both pages and on the
    phone's Home without a `tz` alike."""
    clock(datetime(2026, 12, 13, 0, 30, tzinfo=UTC))  # Sat 12, 16:30 in Los Angeles
    headers = await _page_user(client)
    r = await client.patch(
        "/api/v1/users/me/preferences", headers=headers, json={"time_zone": "America/Los_Angeles"}
    )
    assert r.status_code == 200 and r.json()["time_zone"] == "America/Los_Angeles"
    await _upload(
        client,
        headers,
        [_total("steps", "2026-12-07", 2000), _total("steps", "2026-12-12", 4000)],
    )
    home = (await client.get("/")).text
    measurements = (await client.get("/measurements")).text
    assert _note(home) == _note(measurements)
    note = _note(home)
    assert (
        "Today: Sat 12 Dec · This week: from Mon 7 Dec (your time zone, America/Los_Angeles)"
        in note
    )
    assert _figure(home, "Today") == "4,000"
    assert _figure(home, "This week") == _figure(measurements, "This week") == "6,000"
    summary = (await client.get("/api/v1/home", headers=headers)).json()
    assert summary["timezone"] == "America/Los_Angeles" and summary["today"] == "2026-12-12"
    assert (summary["steps"]["day"], summary["steps"]["steps"]) == ("2026-12-12", 4000)
    # The phone's own zone still wins for its request.
    tokyo = (await client.get("/api/v1/home?tz=Asia/Tokyo", headers=headers)).json()
    assert (tokyo["timezone"], tokyo["today"]) == ("Asia/Tokyo", "2026-12-13")
