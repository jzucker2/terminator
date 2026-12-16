"""GET /home: the phone app's Home tab in one request (today's steps, this week, what needs
doing, Strava's freshness, current injuries, the rotation), in the phone's time zone."""

from datetime import UTC, date, datetime, timedelta

from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import encrypt
from app.models import AppleHealthDaily, StravaAccount, User
from tests.test_activities import _add, _user_id

API = "/api/v1"
# Monday 7 December 2026, 18:00 UTC (the tests' TIMEZONE): a week starting today.
NOW = datetime(2026, 12, 7, 18, tzinfo=UTC)


def _steps(day: date, value: float) -> None:
    with sync_session() as s:
        s.add(AppleHealthDaily(user_id=_user_id(), kind="steps", day=day, value=value))
        s.commit()


def _link() -> None:
    with sync_session() as s:
        s.add(
            StravaAccount(
                user_id=_user_id(),
                athlete_id=4242,
                firstname="Ada",
                scope="read,activity:read_all",
                access_token_enc=encrypt("a"),
                refresh_token_enc=encrypt("r"),
                expires_at=NOW + timedelta(hours=6),
                last_synced_at=NOW - timedelta(hours=2),
            )
        )
        s.commit()


async def _home(client, headers, tz: str | None = None) -> dict:
    r = await client.get(f"{API}/home", params={"tz": tz} if tz else None, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_an_empty_home(client, auth_headers, clock):
    clock(NOW)
    home = await _home(client, auth_headers)
    assert (home["timezone"], home["today"]) == ("UTC", "2026-12-07")
    assert (home["week_start"], home["week_end"]) == ("2026-12-07", "2026-12-13")
    assert home["steps"] == {"day": "2026-12-07", "steps": None, "goal": None, "week": 0}
    assert home["total"]["count"] == 0 and home["by_sport"] == []
    assert home["activities"] == home["needs_doing"] == home["current_injuries"] == []
    assert home["garmin_devices"] == []
    assert home["strava"] is None and home["rotation"] is None


async def test_home_in_one_request(client, auth_headers, clock):
    clock(NOW)
    user_id = _user_id()
    _link()
    with sync_session() as s:
        user = s.get(User, user_id)
        user.daily_step_goal = 8000
        s.add(user)
        s.commit()
    # This week: a run still missing its shoes and name (Garmin), and a workout with a preset.
    run = _add(
        user_id,
        1,
        NOW - timedelta(hours=3),
        name="Morning Run",
        device_name="Garmin Forerunner 265",
        moving_time_s=1800,
    )
    workout = _add(user_id, 2, NOW - timedelta(hours=1), sport_type="Workout", name="Leg Day")
    # Last week: not this week's, but recent enough to need doing (yoga, still Strava's name).
    yoga = _add(user_id, 3, NOW - timedelta(days=2), sport_type="Yoga", name="Morning Yoga")
    # Too old to be asked about.
    _add(user_id, 4, NOW - timedelta(days=10), name="Lunch Run")
    _steps(date(2026, 12, 7), 4200)
    _steps(date(2026, 12, 6), 9000)  # last week's: not in this week's sum
    await client.post(
        f"{API}/injuries", headers=auth_headers, json={"name": "Knee", "started_on": "2026-12-01"}
    )
    await client.post(
        f"{API}/injuries",
        headers=auth_headers,
        json={"name": "Old", "started_on": "2026-11-01", "ended_on": "2026-11-20"},
    )
    r = await client.put(
        f"{API}/rotation/rules",
        headers=auth_headers,
        json={"days": [["Leg Day"], ["Back & Bis"]]},
    )
    assert r.status_code == 200, r.text

    home = await _home(client, auth_headers)
    assert home["steps"] == {"day": "2026-12-07", "steps": 4200, "goal": 8000, "week": 4200}
    assert [a["id"] for a in home["activities"]] == [str(workout), str(run)]  # newest first
    assert home["activities"][1]["missing"] == ["shoes", "name", "stretch"]
    assert home["activities"][1]["attribution"] == "Garmin Forerunner 265"
    assert home["total"]["count"] == 2 and home["total"]["distance_m"] == 10000.0
    assert sorted((b["sport_type"], b["count"]) for b in home["by_sport"]) == [
        ("Run", 1),
        ("Workout", 1),
    ]
    assert home["garmin_devices"] == ["Garmin Forerunner 265"]
    assert [(a["id"], a["missing"]) for a in home["needs_doing"]] == [
        (str(run), ["shoes", "name", "stretch"]),  # Needs doing shows a missing stretch too
        (str(yoga), ["name"]),
    ]
    assert home["strava"]["firstname"] == "Ada"
    assert home["strava"]["webhook"] is get_settings().strava_webhook_enabled
    assert home["strava"]["last_synced_at"].startswith("2026-12-07T16:00")
    assert [i["name"] for i in home["current_injuries"]] == ["Knee"]
    assert home["rotation"]["today"]["date"] == "2026-12-07"
    assert home["rotation"]["today"]["done"] == ["Leg Day"]


async def test_a_rotation_hidden_from_home_isnt_there(client, auth_headers, clock):
    clock(NOW)
    await client.put(
        f"{API}/rotation/rules",
        headers=auth_headers,
        json={"days": [["Leg Day"], ["Back & Bis"]], "show_on_home": False},
    )
    assert (await _home(client, auth_headers))["rotation"] is None


async def test_today_and_the_week_follow_the_phones_time_zone(client, auth_headers, clock):
    """Sunday evening on the server (UTC) is already Monday morning in Tokyo: a new week."""
    clock(datetime(2026, 12, 13, 20, tzinfo=UTC))
    user_id = _user_id()
    sunday = _add(user_id, 1, datetime(2026, 12, 13, 10, tzinfo=UTC), name="Long Run")
    _steps(date(2026, 12, 14), 1500)  # the phone's Monday, already sent
    _steps(date(2026, 12, 13), 12000)
    await client.put(
        f"{API}/rotation/rules", headers=auth_headers, json={"days": [["Leg Day"], ["Back & Bis"]]}
    )

    server = await _home(client, auth_headers)
    assert (server["today"], server["week_start"]) == ("2026-12-13", "2026-12-07")
    assert [a["id"] for a in server["activities"]] == [str(sunday)]
    # Without a time zone, today's steps are the phone's as near as the server can tell: it has
    # sent Monday's already, so Monday's.
    assert server["steps"]["day"] == "2026-12-14" and server["steps"]["steps"] == 1500
    assert server["steps"]["week"] == 12000  # Monday isn't in the server's week

    tokyo = await _home(client, auth_headers, "Asia/Tokyo")
    assert tokyo["timezone"] == "Asia/Tokyo"
    assert (tokyo["today"], tokyo["week_start"], tokyo["week_end"]) == (
        "2026-12-14",
        "2026-12-14",
        "2026-12-20",
    )
    assert tokyo["activities"] == [] and tokyo["total"]["count"] == 0
    assert tokyo["steps"] == {"day": "2026-12-14", "steps": 1500, "goal": None, "week": 1500}
    assert tokyo["rotation"]["today"]["date"] == "2026-12-14"


async def test_a_week_starting_on_sunday(client, auth_headers, clock):
    clock(NOW)
    await client.patch(
        f"{API}/users/me/preferences", headers=auth_headers, json={"week_start": "sunday"}
    )
    home = await _home(client, auth_headers)
    assert (home["week_start"], home["week_end"]) == ("2026-12-06", "2026-12-12")


async def test_an_unknown_time_zone_is_refused(client, auth_headers):
    for tz in ("Mars/Olympus", "../../etc/passwd", "x" * 65):
        r = await client.get(f"{API}/home", params={"tz": tz}, headers=auth_headers)
        assert r.status_code == 422, tz


async def test_home_needs_a_login(client):
    assert (await client.get(f"{API}/home")).status_code == 401
