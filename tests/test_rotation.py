"""The workout rotation: rules, what's next (following what was done), the page and home."""

import itertools
import re
from datetime import date, datetime, time, timedelta

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaActivity, User
from tests.test_web import csrf, signup

API = "/api/v1/rotation"
DAYS = [["Back & Bis", "Planks & Abs"], ["Chest & Tris", "Leg Day"]]
_ids = itertools.count(1000)


# A fixed day, so "yesterday, today, tomorrow" never straddle a midnight mid-test.
TODAY = date(2026, 12, 9)


@pytest.fixture(autouse=True)
def _fixed_day(clock) -> None:
    clock(datetime.combine(TODAY, time(20), get_settings().timezone))


def _today() -> date:
    return TODAY


def _add(days_ago: int, name: str, local_name: str | None = None, hour: int = 7) -> None:
    """An activity at `hour` o'clock server time, `days_ago` days ago."""
    tz = get_settings().timezone
    when = datetime.combine(_today() - timedelta(days=days_ago), time(hour), tz)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        s.add(
            StravaActivity(
                strava_id=next(_ids),
                user_id=user.id,
                name=name,
                local_name=local_name,
                sport_type="Workout",
                start_date=when,
                raw={},
            )
        )
        s.commit()


async def _set(client, headers, days, **extra) -> None:
    r = await client.put(f"{API}/rules", headers=headers, json={"days": days, **extra})
    assert r.status_code == 200, r.text


async def test_no_rotation_lists_only_activities(client, auth_headers):
    _add(1, "Morning Run")
    r = await client.get(API, headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["days"] == []
    assert body["today"]["rotation_day"] is None and body["today"]["workouts"] == []
    assert [a["name"] for a in body["yesterday"]["activities"]] == ["Morning Run"]


async def test_starts_on_the_first_day(client, auth_headers):
    await _set(client, auth_headers, DAYS)
    body = (await client.get(API, headers=auth_headers)).json()
    assert body["yesterday"]["rotation_day"] is None
    assert (body["today"]["rotation_day"], body["today"]["remaining"]) == (1, DAYS[0])
    assert (body["tomorrow"]["rotation_day"], body["tomorrow"]["workouts"]) == (2, DAYS[1])
    assert body["today"]["date"] == _today().isoformat()


async def test_follows_what_was_done_not_the_calendar(client, auth_headers):
    await _set(client, auth_headers, DAYS)
    _add(4, "Back & Bis")  # day 1
    _add(4, "Planks & Abs")
    # Nothing 3 and 2 days ago: missed days shift the rotation instead of skipping day 2.
    _add(1, "Chest & Tris")  # day 2, partly
    _add(1, "Morning Run", hour=9)
    body = (await client.get(API, headers=auth_headers)).json()
    y = body["yesterday"]
    assert (y["rotation_day"], y["done"], y["remaining"]) == (2, ["Chest & Tris"], ["Leg Day"])
    assert [(a["name"], a["workout"]) for a in y["activities"]] == [
        ("Chest & Tris", "Chest & Tris"),
        ("Morning Run", None),
    ]
    assert (body["today"]["rotation_day"], body["tomorrow"]["rotation_day"]) == (1, 2)


async def test_today_counts_what_is_done_so_far(client, auth_headers):
    await _set(client, auth_headers, DAYS)
    _add(1, "Back & Bis")  # day 1 yesterday, so day 2 is on...
    _add(0, "Strava name", local_name="  leg   DAY ")  # ...and started: local name, any case
    body = (await client.get(API, headers=auth_headers)).json()
    t = body["today"]
    assert (t["rotation_day"], t["done"], t["remaining"]) == (2, ["Leg Day"], ["Chest & Tris"])
    assert t["activities"][0]["workout"] == "Leg Day"
    assert body["tomorrow"]["rotation_day"] == 1  # after the last day comes the first


async def _presets(client, headers, sport: str, names: list[str]) -> None:
    r = await client.put(
        f"/api/v1/users/me/name-presets/{sport}", headers=headers, json={"names": names}
    )
    assert r.status_code == 200, r.text


async def test_doing_another_day_today_moves_the_rotation(client, auth_headers):
    await _presets(client, auth_headers, "Run", ["Long Run"])  # any sport type's presets
    await _set(client, auth_headers, [*DAYS, ["Long Run"]])
    _add(1, "Back & Bis")  # day 2 would be next...
    _add(0, "Long Run")  # ...but day 3 was done today
    body = (await client.get(API, headers=auth_headers)).json()
    assert (body["today"]["rotation_day"], body["tomorrow"]["rotation_day"]) == (3, 1)


MANY = [f"W{n}" for n in range(12)]


@pytest.mark.parametrize(
    ("days", "detail"),
    [
        ([["W1"]], "at least two days"),
        ([["W1"], ["W2", "w1"]], "w1 is in more than one day"),
        ([[w] for w in MANY[:8]], "at most 7 days"),
        ([MANY[:11], ["W11"]], "At most 10 workouts"),
        ([["A" * 256], ["W1"]], "255 characters"),
        ([["W1", "Yoga"], ["W2", "Swim"]], "Not one of your name presets: Yoga, Swim."),
    ],
)
async def test_rules_are_checked(client, auth_headers, days, detail):
    await _presets(client, auth_headers, "Workout", MANY)
    r = await client.put(f"{API}/rules", headers=auth_headers, json={"days": days})
    assert r.status_code == 422 and detail in r.json()["detail"]


async def test_rules_are_tidied_and_can_be_removed(client, auth_headers):
    days = [[" back  & BIS ", "", "Planks & Abs", "Back & Bis"], [], ["Leg Day"]]
    await _set(client, auth_headers, days, show_on_home=False)
    r = await client.get(f"{API}/rules", headers=auth_headers)
    # Spelled as the presets are.
    assert r.json() == {
        "days": [["Back & Bis", "Planks & Abs"], ["Leg Day"]],
        "show_on_home": False,
        "paused": [],
        "routines": {},
    }
    await _set(client, auth_headers, [])
    assert (await client.get(f"{API}/rules", headers=auth_headers)).json()["days"] == []
    with sync_session() as s:
        assert s.exec(select(User)).one().workout_rotation is None


async def test_workouts_stay_when_their_preset_goes(client, auth_headers):
    await _set(client, auth_headers, DAYS)
    await _presets(client, auth_headers, "Workout", ["Back & Bis", "Chest & Tris"])
    await _set(client, auth_headers, DAYS)  # Planks & Abs and Leg Day are kept
    await _set(client, auth_headers, [["Back & Bis"], ["Chest & Tris"]])
    r = await client.put(f"{API}/rules", headers=auth_headers, json={"days": DAYS})
    assert r.status_code == 422  # once dropped, they're gone


async def test_dates_follow_the_callers_time_zone(client, auth_headers):
    """At 8pm on the server (UTC) it's already tomorrow morning in Tokyo, so a workout done at
    10am the server's today was the phone's yesterday. GET /rotation and GET /home agree for the
    same `tz` (#76: a client labelling the server's dates from its own calendar was off a day)."""
    assert get_settings().timezone.key == "UTC"  # what the times below are written in
    await _set(client, auth_headers, DAYS)
    _add(0, "Back & Bis", hour=10)

    server = (await client.get(API, headers=auth_headers)).json()
    assert server["today"]["date"] == "2026-12-09"
    assert server["today"]["done"] == ["Back & Bis"]

    tokyo = (await client.get(API, params={"tz": "Asia/Tokyo"}, headers=auth_headers)).json()
    assert (tokyo["yesterday"]["date"], tokyo["today"]["date"]) == ("2026-12-09", "2026-12-10")
    assert tokyo["yesterday"]["done"] == ["Back & Bis"] and tokyo["today"]["done"] == []
    # Day 1 was done yesterday there, so today is day 2; on the server's day, still day 1.
    assert (tokyo["today"]["rotation_day"], server["today"]["rotation_day"]) == (2, 1)

    home = await client.get("/api/v1/home", params={"tz": "Asia/Tokyo"}, headers=auth_headers)
    assert home.json()["rotation"] == tokyo


async def test_an_unknown_time_zone_is_refused(client, auth_headers):
    for tz in ("Mars/Olympus", "../../etc/passwd", "x" * 65):
        r = await client.get(API, params={"tz": tz}, headers=auth_headers)
        assert r.status_code == 422, tz


async def test_needs_a_login(client):
    assert (await client.get(API)).status_code == 401


# The default Workout presets, in the order the page lists them.
DEFAULTS = ["Planks & Abs", "Back & Bis", "Chest & Tris", "Leg Day", "Post Run Stretch"]


def _form(token: str, numbers: list[str], **extra: str) -> dict:
    return {"workout": DEFAULTS, "day": numbers, "csrf": token, **extra}


async def test_gui_page_picks_days_for_presets(client):
    await signup(client)
    r = await client.get("/rotation")
    assert r.status_code == 200 and "Choose the days" in r.text
    assert r.text.count('name="workout"') == len(DEFAULTS)
    assert 'aria-label="Day for Leg Day"' in r.text
    r = await client.post(
        "/rotation", data=_form(csrf(client), ["1", "1", "2", "2", ""], show_on_home="true")
    )
    assert (r.status_code, r.headers["location"]) == (303, "/rotation?msg=rotation_saved")
    _add(1, "Back & Bis")
    _add(1, "Leg Day", hour=9)  # day 2's, on a day 1 day: listed under "Also"
    r = await client.get("/rotation")
    assert 'aria-label="Today"' in r.text and "Chest &amp; Tris" in r.text
    assert "✓" in r.text  # yesterday's Back & Bis
    assert "Also: <a" in r.text and ">Leg Day</a>" in r.text
    assert '<option value="2" selected>Day 2</option>' in r.text

    # The default presets' icons, before each workout (done or not) and in the table.
    def icon(name: str) -> str:
        return r'<svg class="icon"[^>]*><use [^>]*#' + name + r'"/></svg>'

    assert re.search("✓</span> " + icon("curl") + "Back &amp; Bis", r.text)
    assert re.search("<li>" + icon("bench") + "Chest &amp; Tris</li>", r.text)
    assert re.search("<td>" + icon("squat") + "Leg Day</td>", r.text)
    home = await client.get("/")
    assert 'aria-label="Tomorrow"' in home.text and 'href="/rotation"' in home.text


@pytest.mark.parametrize(
    ("numbers", "detail"),
    [
        (["1", "", "3", "", ""], "Day 2 has no workouts"),
        (["1", "1", "1", "1", ""], "at least two days"),
        (["9", "1", "", "", ""], "Choose a day"),
    ],
)
async def test_gui_reports_errors_as_given(client, numbers, detail):
    await signup(client)
    r = await client.post("/rotation", data=_form(csrf(client), numbers))
    assert r.status_code == 400 and detail in r.text
    if numbers[0] == "1":
        assert '<option value="1" selected>Day 1</option>' in r.text  # as given, to fix


async def test_gui_hides_it_from_home_and_no_csrf_is_refused(client):
    await signup(client)
    token = csrf(client)
    r = await client.post("/rotation", data=_form(token, ["1", "2", "", "", ""]))
    assert r.status_code == 303
    assert 'aria-label="Today"' not in (await client.get("/")).text  # show_on_home unticked
    r = await client.post("/rotation", data=_form(token, [""] * 5))
    assert r.headers["location"] == "/rotation?msg=rotation_removed"
    r = await client.post("/rotation", data={"workout": DEFAULTS, "day": ["1", "2", "", "", ""]})
    assert r.status_code == 403


async def test_gui_without_presets_points_to_settings(client):
    await signup(client)
    for sport in ("Workout",):
        await client.post(
            "/settings/presets", data={"sport": sport, "names": "", "csrf": csrf(client)}
        )
    r = await client.get("/rotation")
    assert "You have no name presets yet" in r.text and 'name="workout"' not in r.text


async def test_clear_asks_first_and_removes_it(client, auth_headers):
    await signup(client, "walker@example.com")
    token = csrf(client)
    assert "Clear rotation" not in (await client.get("/rotation")).text  # nothing to clear
    await client.post("/rotation", data=_form(token, ["1", "2", "", "", ""]))
    page = (await client.get("/rotation")).text
    assert 'class="clear-rotation" data-confirm="Clear your rotation?"' in page
    assert (await client.post("/rotation/clear")).status_code == 403  # no CSRF token
    r = await client.post("/rotation/clear", data={"csrf": token})
    assert r.headers["location"] == "/rotation?msg=rotation_removed"
    assert "Clear rotation" not in (await client.get("/rotation")).text
    # The API's user (auth_headers) is someone else: theirs is cleared with DELETE.
    await _set(client, auth_headers, DAYS)
    r = await client.delete(f"{API}/rules", headers=auth_headers)
    assert r.status_code == 204
    assert (await client.get(f"{API}/rules", headers=auth_headers)).json()["days"] == []


async def test_another_days_workout_is_listed_not_dropped(client, auth_headers):
    await _set(client, auth_headers, DAYS)
    _add(1, "Back & Bis")  # day 1 wins yesterday (two of its workouts)...
    _add(1, "Planks & Abs", hour=8)
    _add(1, "Leg Day", hour=9)  # ...so day 2's Leg Day isn't on its checklist
    y = (await client.get(API, headers=auth_headers)).json()["yesterday"]
    assert (y["rotation_day"], y["done"]) == (1, DAYS[0])
    assert [(a["name"], a["workout"]) for a in y["activities"]] == [
        ("Back & Bis", "Back & Bis"),
        ("Planks & Abs", "Planks & Abs"),
        ("Leg Day", None),
    ]


THREE = [["Back & Bis", "Planks & Abs"], ["Chest & Tris"], ["Leg Day"]]


async def test_paused_workouts_are_left_out_and_their_days_skipped(client, auth_headers):
    # " leg day": any spelling; "Yoga" isn't in a day, so it's dropped.
    await _set(client, auth_headers, THREE, paused=["Planks & Abs", " leg day", "Yoga"])
    rules = (await client.get(f"{API}/rules", headers=auth_headers)).json()
    assert rules["paused"] == ["Planks & Abs", "Leg Day"]
    assert rules["days"] == THREE  # still in their days
    _add(1, "Chest & Tris")  # day 2 yesterday: day 3 is all paused, so day 1 is next
    body = (await client.get(API, headers=auth_headers)).json()
    assert body["paused"] == ["Planks & Abs", "Leg Day"]
    assert (body["today"]["rotation_day"], body["today"]["workouts"]) == (1, ["Back & Bis"])
    assert body["tomorrow"]["rotation_day"] == 2


async def test_a_paused_workout_done_still_counts_its_day(client, auth_headers):
    await _set(client, auth_headers, THREE, paused=["Leg Day"])
    _add(1, "Leg Day")  # done anyway: day 3, so day 1 comes next
    body = (await client.get(API, headers=auth_headers)).json()
    assert body["yesterday"]["rotation_day"] == 3
    assert body["yesterday"]["workouts"] == []  # not planned...
    assert body["yesterday"]["activities"][0]["workout"] is None  # ...so listed as "Also"
    assert body["today"]["rotation_day"] == 1


async def test_everything_paused_plans_nothing(client, auth_headers):
    await _set(client, auth_headers, DAYS, paused=[w for day in DAYS for w in day])
    body = (await client.get(API, headers=auth_headers)).json()
    assert body["today"]["rotation_day"] is None and body["today"]["workouts"] == []
    assert body["tomorrow"]["rotation_day"] is None


async def test_unpausing_and_removing_the_rotation(client, auth_headers):
    await _set(client, auth_headers, DAYS, paused=["Leg Day"])
    await _set(client, auth_headers, DAYS)  # replacing the rules without it turns it back on
    assert (await client.get(f"{API}/rules", headers=auth_headers)).json()["paused"] == []
    await _set(client, auth_headers, [], paused=["Leg Day"])  # no days: nothing kept
    assert (await client.get(f"{API}/rules", headers=auth_headers)).json()["paused"] == []


async def test_gui_pauses_workouts(client):
    await signup(client)
    data = _form(csrf(client), ["1", "1", "2", "2", ""], paused=["Leg Day", "Post Run Stretch"])
    r = await client.post("/rotation", data=data)
    assert (r.status_code, r.headers["location"]) == (303, "/rotation?msg=rotation_saved")
    r = await client.get("/rotation")
    assert re.search(r'value="Leg Day" aria-label="Pause Leg Day" checked', r.text)
    assert re.search(r'value="Back &amp; Bis" aria-label="Pause Back &amp; Bis" >', r.text)
    assert "Paused for now: Leg Day." in r.text  # not in a day: Post Run Stretch dropped
    # An error keeps what was ticked.
    data = _form(csrf(client), ["1", "", "3", "", ""], paused=["Chest & Tris"])
    r = await client.post("/rotation", data=data)
    assert r.status_code == 400
    assert re.search(r'aria-label="Pause Chest &amp; Tris" checked', r.text)
    assert not re.search(r'aria-label="Pause Leg Day" checked', r.text)


async def test_gui_says_when_a_day_is_all_paused(client):
    await signup(client)
    # Day 1: Planks & Abs, Back & Bis; day 2: Chest & Tris; day 3: Leg Day (paused).
    data = _form(csrf(client), ["1", "1", "2", "3", ""], paused=["Leg Day"])
    assert (await client.post("/rotation", data=data)).status_code == 303
    _add(1, "Leg Day")  # done anyway yesterday: day 3, all paused
    page = (await client.get("/rotation")).text
    yesterday = page.split('aria-label="Yesterday"')[1].split("</section>")[0]
    assert "Day 3" in yesterday and "Its workouts are all paused." in yesterday
    assert "Nothing from the rotation" not in yesterday
    data = _form(csrf(client), ["1", "1", "2", "3", ""], paused=DEFAULTS)
    assert (await client.post("/rotation", data=data)).status_code == 303
    page = (await client.get("/rotation")).text
    today = page.split('aria-label="Today"')[1].split("</section>")[0]
    assert "Nothing planned: every workout is paused." in today
