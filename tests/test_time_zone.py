"""A time zone of the user's own (`time_zone`): every calendar question asked for them (today,
this week, which day something fell on, times shown, the check-in reminder's hour) is answered
in it, and in the server's TIMEZONE until they pick one. (Today and This week for daily totals:
tests/test_apple_health_daily.py.)"""

from datetime import UTC, date, datetime, timedelta

from app.core import time as server_time
from app.core.config import get_settings
from app.services import users
from app.worker import followups
from tests.test_activities import _add, _user_id
from tests.test_more_notifications import (
    _check_ins,
    _injury,
    _maintenance,
    _reminders_on,
    _set,
    _user,
)
from tests.test_push import fake_apns, public_key  # noqa: F401 (fixtures)
from tests.test_web import csrf, signup

API = "/api/v1"
PREFS = f"{API}/users/me/preferences"
# Monday 7 December 2026, 18:00 UTC: 10:00 that morning in Los Angeles, already 07:00 on
# Tuesday the 8th in Auckland.
NOW = datetime(2026, 12, 7, 18, tzinfo=UTC)


async def _zone(client, headers, name: str) -> dict:
    r = await client.patch(PREFS, headers=headers, json={"time_zone": name})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_zone_falls_back_to_the_servers():
    server = get_settings().timezone
    assert server_time.zone(None) == server_time.zone("") == server
    assert server_time.zone("Mars/Olympus_Mons") == server  # one this server doesn't know
    assert str(server_time.zone("Asia/Tokyo")) == "Asia/Tokyo"


async def test_the_preference_over_the_api(client, auth_headers, monkeypatch):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert me["time_zone"] is None  # the server's until picked
    assert (await _zone(client, auth_headers, "America/New_York"))["time_zone"] == (
        "America/New_York"
    )
    # Left out: unchanged. "": back to the server's.
    r = await client.patch(PREFS, headers=auth_headers, json={"units": "imperial"})
    assert r.json()["time_zone"] == "America/New_York"
    assert (await _zone(client, auth_headers, ""))["time_zone"] is None
    for bad in ("Mars/Olympus_Mons", "../etc/passwd", "x" * 65):
        r = await client.patch(PREFS, headers=auth_headers, json={"time_zone": bad})
        assert r.status_code == 422, bad
    # One Python knows and the database doesn't (its totals would fail): refused, unchanged.

    async def unknown(*_args) -> bool:
        return False

    monkeypatch.setattr(users, "_postgres_knows", unknown)
    r = await client.patch(PREFS, headers=auth_headers, json={"time_zone": "Asia/Tokyo"})
    assert r.status_code == 422 and _user().time_zone is None


async def test_the_database_knows_the_zones_people_pick():
    """Totals bucket times in the user's zone in the database: a sample of zones works there
    (one it doesn't know is refused when saved, as above)."""
    from sqlalchemy import text

    from app.core.db import sync_session

    with sync_session() as s:
        known = {row[0] for row in s.exec(text("SELECT name FROM pg_timezone_names"))}
    for name in ("America/Los_Angeles", "Pacific/Auckland", "Asia/Kolkata", "Europe/London"):
        assert name in server_time.known_zones() and name in known


async def test_the_settings_page(client):
    await signup(client)
    page = (await client.get("/settings")).text
    assert f'<option value="server" selected>The server\'s ({get_settings().timezone})' in page
    assert '<option value="Pacific/Auckland" >' in page

    async def save(zone: str):
        return await client.post(
            "/settings/preferences", data={"time_zone": zone, "csrf": csrf(client)}
        )

    r = await save("Pacific/Auckland")
    assert r.status_code == 303 and "preferences_saved" in r.headers["location"]
    assert _user().time_zone == "Pacific/Auckland"
    assert '<option value="Pacific/Auckland" selected>' in (await client.get("/settings")).text
    r = await save("Mars/Olympus_Mons")
    assert "time_zone_invalid" in r.headers["location"]
    assert _user().time_zone == "Pacific/Auckland"  # nothing changed
    await save("server")
    assert _user().time_zone is None


async def test_injury_dates_are_the_users(client, auth_headers, clock):
    """In Auckland it's already Tuesday the 8th: an injury can start then and a check-in be
    for then, though the server's day is still Monday."""
    clock(NOW)
    tuesday = {"name": "Sore calf", "started_on": "2026-12-08"}
    r = await client.post(f"{API}/injuries", headers=auth_headers, json=tuesday)
    assert r.status_code == 422  # after the server's today
    await _zone(client, auth_headers, "Pacific/Auckland")
    r = await client.post(f"{API}/injuries", headers=auth_headers, json=tuesday)
    assert r.status_code == 201, r.text
    injury_id = r.json()["id"]
    r = await client.post(
        f"{API}/injuries/{injury_id}/check-ins", headers=auth_headers, json={"pain": 2}
    )
    assert r.status_code == 201 and r.json()["checked_on"] == "2026-12-08"
    course = (await client.get(f"{API}/injuries/{injury_id}/course", headers=auth_headers)).json()
    assert [d["date"] for d in course] == ["2026-12-08"]


async def test_totals_and_filters_are_in_the_users_zone(client, auth_headers, clock):
    """A run at 03:00 UTC on 1 December was the evening of 30 November in Los Angeles: its
    month there is November, and `after=2026-12-01T00:00` (no offset) leaves it out."""
    clock(NOW)
    _add(_user_id(), 1, datetime(2026, 12, 1, 3, tzinfo=UTC))
    totals = f"{API}/activities/totals?period=month"
    server = (await client.get(totals, headers=auth_headers)).json()
    assert [b["start"] for b in server["buckets"]] == ["2026-12-01"]
    since = f"{API}/activities?after=2026-12-01T00:00:00"
    assert len((await client.get(since, headers=auth_headers)).json()["items"]) == 1
    await _zone(client, auth_headers, "America/Los_Angeles")
    there = (await client.get(totals, headers=auth_headers)).json()
    assert there["timezone"] == "America/Los_Angeles"
    assert [b["start"] for b in there["buckets"]] == ["2026-11-01"]
    assert (await client.get(since, headers=auth_headers)).json()["items"] == []


async def test_times_are_read_and_shown_in_the_users_zone(client, clock):
    """A measurement added at 10:00 without an offset is 10:00 in Los Angeles (18:00 UTC), and
    the page shows it as 10:00 there."""
    clock(NOW)
    await signup(client)
    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": "hunter2hunter2"}
    )
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    await _zone(client, headers, "America/Los_Angeles")
    body = {"kind": "weight", "value": 70, "measured_at": "2026-12-07T10:00:00"}
    r = await client.post(f"{API}/apple-health/measurements", headers=headers, json=body)
    assert r.status_code == 201, r.text
    assert datetime.fromisoformat(r.json()["measured_at"]) == NOW
    page = (await client.get("/measurements?kind=weight")).text
    assert "America/Los_Angeles" in page and "10:00" in page and "18:00" not in page


async def test_the_check_in_reminder_is_at_the_users_hour(
    auth_headers, fake_apns, queue, clock, in_worker
):
    """7 pm in Los Angeles is 03:00 UTC the next day: the reminder goes then, for their
    Monday, not at 7 pm UTC."""
    _reminders_on(hour=19)
    _set(time_zone="America/Los_Angeles")
    _injury(date(2026, 12, 4))
    assert _maintenance(queue, clock, NOW.replace(hour=19, minute=5))  # 11:05 there
    assert _check_ins(fake_apns) == []
    assert _maintenance(queue, clock, datetime(2026, 12, 8, 2, 30, tzinfo=UTC))  # 18:30
    assert _check_ins(fake_apns) == []
    assert _maintenance(queue, clock, datetime(2026, 12, 8, 3, 5, tzinfo=UTC))  # 19:05
    assert [c["day"] for c in _check_ins(fake_apns)] == ["2026-12-07"]
    # Once on their day: the next hours (their Monday still) send nothing more.
    assert _maintenance(queue, clock, datetime(2026, 12, 8, 4, 5, tzinfo=UTC))
    assert len(_check_ins(fake_apns)) == 1
    # Their day is over at 08:00 UTC: a retry after that is too late.
    clock(datetime(2026, 12, 8, 8, 30, tzinfo=UTC))
    assert followups.send_check_in_reminder(str(_user_id()), "2026-12-07") == "too_late"
    # Their Tuesday's reminder goes at their 7 pm again.
    assert _maintenance(queue, clock, datetime(2026, 12, 9, 3, 5, tzinfo=UTC))
    assert [c["day"] for c in _check_ins(fake_apns)] == ["2026-12-07", "2026-12-08"]


async def test_home_and_the_rotation_follow_it(client, auth_headers, clock):
    """Without the phone's `tz`, the user's zone; with it, the phone's."""
    clock(NOW)
    await _zone(client, auth_headers, "Pacific/Auckland")
    home = (await client.get(f"{API}/home", headers=auth_headers)).json()
    assert (home["timezone"], home["today"]) == ("Pacific/Auckland", "2026-12-08")
    rotation = (await client.get(f"{API}/rotation", headers=auth_headers)).json()
    assert rotation["today"]["date"] == "2026-12-08"
    phone = (await client.get(f"{API}/rotation?tz=UTC", headers=auth_headers)).json()
    assert phone["today"]["date"] == (NOW.date()).isoformat()
    assert NOW.date() + timedelta(days=1) == date(2026, 12, 8)
