"""Comparing weeks: GET /home's recent_weeks (the last 8, zeros included), runs counted
together (sports.SPORT_GROUPS, in GET /labels), and Home's cards each against the week before,
with the small chart of the last weeks; "Running" as a choice in the sport filters."""

from datetime import UTC, datetime, timedelta

import pytest

from app.services import labels, sports
from app.web import charts
from tests.test_activities import _add, _user_id
from tests.test_web import signup

API = "/api/v1"
# Wednesday 9 December 2026 (the tests' TIMEZONE is UTC): this week is Mon 7 to Sun 13.
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


def _day(year: int, month: int, day: int, hour: int = 8) -> datetime:
    return datetime(year, month, day, hour, tzinfo=UTC)


def _activities() -> None:
    user = _user_id()
    # This week: runs of two kinds (together "Running") and yoga.
    _add(user, 1, _day(2026, 12, 8), distance_m=10000.0, moving_time_s=3000)
    _add(user, 2, _day(2026, 12, 9), sport_type="TrailRun", distance_m=5000.0, moving_time_s=1800)
    _add(user, 3, _day(2026, 12, 8, 18), sport_type="Yoga", distance_m=0.0, moving_time_s=3600)
    # Last week (Mon 30 Nov to Sun 6 Dec).
    _add(
        user,
        4,
        _day(2026, 12, 1),
        distance_m=8000.0,
        moving_time_s=2400,
        device_name="Garmin Forerunner 265",
    )
    _add(user, 5, _day(2026, 12, 6, 20), sport_type="Yoga", distance_m=0.0, moving_time_s=5400)
    # Three weeks back, and one too long ago for the 8 weeks.
    _add(user, 6, _day(2026, 11, 17), distance_m=6000.0, moving_time_s=1900)
    _add(user, 7, _day(2026, 10, 1), distance_m=20000.0, moving_time_s=7000)


@pytest.mark.no_database
def test_a_week_against_the_one_before_in_words():
    assert charts.versus(15000, 8000, 1, "distance", "last week") == "▲ 7.0 km vs last week"
    assert charts.versus(3600, 5400, 1, "time", "last week") == "▼ 30:00 vs last week"
    assert charts.versus(8000, 8020, 2, "distance", "last week") == "Same as last week"
    assert charts.versus(5000, 0, 0, "distance", "the week before") == "None the week before"
    # Activities the week before without any of the measure (a run with no distance): zero.
    assert charts.versus(5000, 0, 1, "distance", "last week") == "▲ 5.0 km vs last week"
    assert charts.versus(0, 0, 1, "distance", "last week") == "Same as last week"
    assert charts.versus(0, 8000, 1, "distance", "last week") == "▼ 8.0 km vs last week"
    assert charts.versus(16093.44, 8046.72, 1, "distance", "last week", "imperial") == (
        "▲ 5.0 mi vs last week"
    )


@pytest.mark.no_database
def test_runs_count_together():
    assert sports.sport_types_for("Running") == ("Run", "TrailRun", "VirtualRun")
    assert sports.sport_types_for("Ride") == ("Ride",)
    assert [sports.group_of(s) for s in ("Run", "TrailRun", "VirtualRun", "Yoga")] == [
        "Running",
        "Running",
        "Running",
        "Yoga",
    ]
    # A group's name is never one of Strava's sport types (it would be ambiguous in a filter).
    assert not set(sports.SPORT_GROUPS) & set(labels.SPORT_ICONS)


@pytest.mark.no_database
def test_small_bars():
    bars = charts.mini_bars([0, 5, 10], ["a", "b", "c"], 2)
    assert [b.height for b in bars.bars] == [0, charts.MINI_HEIGHT / 2, charts.MINI_HEIGHT]
    assert [b.shown for b in bars.bars] == [False, False, True]
    assert bars.width == 3 * charts.MINI_BAR + 2 * charts.MINI_GAP
    assert charts.mini_bars([0.1, 100], ["a", "b"], 1).bars[0].height == 2  # still visible


async def test_home_has_the_last_eight_weeks(client, auth_headers, clock):
    clock(NOW)
    _activities()
    home = (await client.get(f"{API}/home", headers=auth_headers)).json()
    weeks = home["recent_weeks"]
    assert [w["week_start"] for w in weeks] == [
        (datetime(2026, 10, 19) + timedelta(weeks=i)).date().isoformat() for i in range(8)
    ]
    assert weeks[-1]["week_end"] == "2026-12-13"
    # This week is the summary's own; last week is whole; empty weeks are zeros.
    assert weeks[-1]["total"] == home["total"]
    assert weeks[-1]["by_sport"] == home["by_sport"]
    assert (weeks[-2]["total"]["count"], weeks[-2]["total"]["distance_m"]) == (2, 8000.0)
    # A tie on count: more time first, as in by_sport.
    assert [s["sport_type"] for s in weeks[-2]["by_sport"]] == ["Yoga", "Run"]
    assert weeks[-4]["total"]["count"] == 1 and weeks[-3]["total"]["count"] == 0
    assert weeks[-3]["by_sport"] == []
    assert sum(w["total"]["count"] for w in weeks) == 6  # October's run is too long ago
    # Last week's run was a Garmin's: named beside the weeks, not this week's totals.
    assert home["recent_garmin_devices"] == ["Garmin Forerunner 265"]
    assert home["garmin_devices"] == []

    groups = (await client.get(f"{API}/labels", headers=auth_headers)).json()["sport_groups"]
    assert groups == [
        {
            "group": "Running",
            "label": "Running",
            "icon": "run",
            "sport_types": ["Run", "TrailRun", "VirtualRun"],
        }
    ]


async def test_homes_cards_and_chart_compare_weeks(client, clock):
    clock(NOW)
    await signup(client)
    _activities()
    page = (await client.get("/")).text
    # Runs together on one card, against last week's; yoga by its time.
    assert "Running</h2>" in page and "15.0 km" in page
    assert "▲ 7.0 km vs last week" in page
    assert "▼ 30:00 vs last week" in page
    assert "Last week: 2 activities · 2:10:00 · 8.0 km" in page
    link = "sport=Running&after=2026-12-07&before=2026-12-13"
    assert link in page.replace("&amp;", "&")
    # The small chart: runs' distance and yoga's time, a bar a week, this week's last.
    assert "Last 8 weeks" in page
    assert "Week of 7 Dec: 15.0 km" in page and "Week of 30 Nov: 8.0 km" in page
    assert "Week of 7 Dec: 1:00:00" in page
    assert "15.0 km this week" in page
    assert page.count('class="shown"') == 2
    assert "Includes data from Garmin Forerunner 265." in page

    # A past week is against the one before it.
    page = (await client.get("/?week=2026-12-01")).text
    assert "None the week before" in page and "Nothing the week before." in page
    assert "8.0 km that week" in page

    # "Running" in the sport filters: every kind of run.
    page = (await client.get("/activities?sport=Running")).text
    assert "Activity 1" in page and "Activity 2" in page and "Activity 3" not in page
    assert '<option value="Running" selected>Running, every kind (5)</option>' in page
    r = await client.get("/totals?period=week&sport=Running")
    assert r.status_code == 200 and '<option value="Running" selected>' in r.text


async def test_a_group_with_one_kind_is_still_a_choice_once_chosen(client, clock):
    clock(NOW)
    await signup(client)
    _add(_user_id(), 1, _day(2026, 12, 8))  # plain runs only: no "Running" choice offered
    page = (await client.get("/activities")).text
    assert 'value="Running"' not in page
    # Home's card links to it, so the filter shows it chosen rather than "All".
    page = (await client.get("/")).text
    assert "sport=Running&amp;" in page
    page = (await client.get("/activities?sport=Running")).text
    assert '<option value="Running" selected>Running, every kind (1)</option>' in page
    page = (await client.get("/totals?sport=Running")).text
    assert '<option value="Running" selected>Running, every kind</option>' in page


async def test_weeks_follow_the_users_week_start(client, auth_headers, clock):
    clock(NOW)
    r = await client.patch(
        f"{API}/users/me/preferences", json={"week_start": "sunday"}, headers=auth_headers
    )
    assert r.status_code == 200, r.text
    _add(_user_id(), 1, _day(2026, 12, 6, 20))  # Sunday evening: this week's, from Sunday
    _add(_user_id(), 2, _day(2026, 12, 5, 20))  # Saturday: last week's
    weeks = (await client.get(f"{API}/home", headers=auth_headers)).json()["recent_weeks"]
    assert (weeks[-1]["week_start"], weeks[-1]["week_end"]) == ("2026-12-06", "2026-12-12")
    assert weeks[0]["week_start"] == "2026-10-18"
    assert [w["total"]["count"] for w in weeks[-2:]] == [1, 1]


async def test_activities_without_a_sport_type_are_other_on_the_chart_too(client, clock):
    clock(NOW)
    await signup(client)
    _add(_user_id(), 1, _day(2026, 12, 8), sport_type=None)
    page = (await client.get("/")).text
    trend = page[page.index('class="card trend"') :]
    assert "Other" in trend and "unknown" not in trend
