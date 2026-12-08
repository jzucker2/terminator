"""GET /activities/totals: sums per week, month or year."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.core.config import get_settings
from tests.test_activities import _add, _user_id, other_headers, seeded  # noqa: F401

URL = "/api/v1/activities/totals"


def _starts(body: dict) -> list[str]:
    return [b["start"] for b in body["buckets"]]


async def test_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


async def test_empty(client, auth_headers):
    body = (await client.get(URL, headers=auth_headers)).json()
    assert body["buckets"] == []
    assert body["total"] == {
        "count": 0,
        "distance_m": 0.0,
        "moving_time_s": 0,
        "elapsed_time_s": 0,
        "total_elevation_gain_m": 0.0,
    }
    assert (body["period"], body["timezone"], body["by_sport"]) == ("month", "UTC", False)
    assert body["week_start"] == "monday"


async def test_monthly_by_default_undated_left_out(client, auth_headers, seeded):
    # seeded: Run 2026-01-10, Ride 2026-02-10, Run 2026-03-10, and one Run with no date.
    body = (await client.get(URL, headers=auth_headers)).json()
    assert _starts(body) == ["2026-01-01", "2026-02-01", "2026-03-01"]
    assert [b["count"] for b in body["buckets"]] == [1, 1, 1]
    assert all(b["sport_type"] is None for b in body["buckets"])
    assert body["total"]["count"] == 3
    assert body["total"]["distance_m"] == pytest.approx(15000.0)


async def test_year_and_week(client, auth_headers, seeded):
    body = (await client.get(URL, headers=auth_headers, params={"period": "year"})).json()
    assert _starts(body) == ["2026-01-01"]
    assert body["buckets"][0]["count"] == 3

    body = (await client.get(URL, headers=auth_headers, params={"period": "week"})).json()
    starts = [date.fromisoformat(s) for s in _starts(body)]
    assert all(d.weekday() == 0 for d in starts)  # Mondays
    assert starts[0] == date(2026, 1, 5)  # Saturday 2026-01-10 is in the week of Jan 5


async def test_by_sport(client, auth_headers, seeded):
    _add(_user_id(), 5, datetime(2026, 1, 20, tzinfo=UTC), sport_type="Ride")
    _add(_user_id(), 6, datetime(2026, 1, 21, tzinfo=UTC), sport_type=None)
    params = {"by_sport": "true"}
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    rows = [(b["start"], b["sport_type"], b["count"]) for b in body["buckets"]]
    assert rows == [
        ("2026-01-01", "Ride", 1),
        ("2026-01-01", "Run", 1),
        ("2026-01-01", "unknown", 1),
        ("2026-02-01", "Ride", 1),
        ("2026-03-01", "Run", 1),
    ]
    assert body["total"]["count"] == 5


async def test_sums_treat_missing_values_as_zero(client, auth_headers):
    uid = _user_id()
    day = datetime(2026, 5, 3, tzinfo=UTC)
    _add(uid, 30, day, moving_time_s=1800, elapsed_time_s=2000, total_elevation_gain_m=12.5)
    _add(uid, 31, day, distance_m=None, moving_time_s=600, elapsed_time_s=None)
    bucket = (await client.get(URL, headers=auth_headers)).json()["buckets"][0]
    assert bucket["count"] == 2
    assert bucket["distance_m"] == pytest.approx(5000.0)
    assert bucket["moving_time_s"] == 2400
    assert bucket["elapsed_time_s"] == 2000
    assert bucket["total_elevation_gain_m"] == pytest.approx(12.5)


async def test_filters_apply(client, auth_headers, seeded):
    params = {"sport_type": "Run", "after": "2026-02-01"}
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert _starts(body) == ["2026-03-01"]


async def test_buckets_follow_server_timezone(client, auth_headers, monkeypatch):
    # 03:00 UTC on March 1 is still February 28 in Los Angeles.
    _add(_user_id(), 40, datetime(2026, 3, 1, 3, tzinfo=UTC))
    assert _starts((await client.get(URL, headers=auth_headers)).json()) == ["2026-03-01"]
    monkeypatch.setattr(get_settings(), "timezone", ZoneInfo("America/Los_Angeles"))
    body = (await client.get(URL, headers=auth_headers)).json()
    assert _starts(body) == ["2026-02-01"]
    assert body["timezone"] == "America/Los_Angeles"


async def test_only_own_activities(client, auth_headers, other_headers, seeded):
    body = (await client.get(URL, headers=other_headers)).json()
    assert body["buckets"] == []


@pytest.mark.parametrize("params", [{"period": "day"}, {"by_sport": "maybe"}])
async def test_bad_params(client, auth_headers, params):
    assert (await client.get(URL, headers=auth_headers, params=params)).status_code == 422


async def test_weeks_can_start_on_sunday(client, auth_headers):
    user_id = _user_id()
    _add(user_id, 1, datetime(2026, 11, 29, 12, tzinfo=UTC))  # Sunday
    _add(user_id, 2, datetime(2026, 11, 30, 12, tzinfo=UTC))  # Monday
    _add(user_id, 3, datetime(2026, 12, 5, 23, tzinfo=UTC))  # Saturday, late

    body = (await client.get(URL, headers=auth_headers, params={"period": "week"})).json()
    assert body["week_start"] == "monday"
    assert [(b["start"], b["count"]) for b in body["buckets"]] == [
        ("2026-11-23", 1),
        ("2026-11-30", 2),
    ]

    params = {"period": "week", "week_start": "sunday"}
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert body["week_start"] == "sunday"
    assert [(b["start"], b["count"]) for b in body["buckets"]] == [("2026-11-29", 3)]

    # Months and years don't depend on it.
    params = {"period": "month", "week_start": "sunday"}
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert [b["start"] for b in body["buckets"]] == ["2026-11-01", "2026-12-01"]


async def test_weeks_follow_the_users_preference(client, auth_headers):
    from sqlmodel import select

    from app.core.db import sync_session
    from app.models import User
    from app.models.user import WeekStart

    _add(_user_id(), 1, datetime(2026, 11, 29, 12, tzinfo=UTC))  # Sunday
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.week_start = WeekStart.sunday
        s.add(user)
        s.commit()
    body = (await client.get(URL, headers=auth_headers, params={"period": "week"})).json()
    assert [b["start"] for b in body["buckets"]] == ["2026-11-29"]
    params = {"period": "week", "week_start": "monday"}  # the parameter wins
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert [b["start"] for b in body["buckets"]] == ["2026-11-23"]
