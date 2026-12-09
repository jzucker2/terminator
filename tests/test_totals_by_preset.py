"""Totals by name preset (GET /activities/totals?by_preset=true), the preset filter, and the
Totals page split by preset."""

import re
from datetime import UTC, datetime

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import User
from app.services import presets
from tests.test_activities import _add, _user_id
from tests.test_web import signup

TOTALS = "/api/v1/activities/totals"
LIST = "/api/v1/activities"
COUNT = "/api/v1/activities/count"
JAN, FEB = datetime(2026, 1, 10, 8, tzinfo=UTC), datetime(2026, 2, 10, 8, tzinfo=UTC)


def _workouts(uid=None) -> None:
    """Workouts named as the default presets in various ways, and two that aren't presets."""
    uid = uid or _user_id()
    workout = {"sport_type": "Workout", "distance_m": 0.0}
    _add(uid, 1, JAN, name="Leg Day", moving_time_s=1800, **workout)
    _add(uid, 2, JAN, name="  leg   DAY ", moving_time_s=1200, **workout)  # spacing, case
    _add(uid, 3, FEB, name="Morning Workout", local_name="Back & Bis", moving_time_s=600, **workout)
    # Renamed with the preset, then renamed on Strava: the link wins.
    _add(uid, 4, FEB, name="Chest day", preset_name="Chest & Tris", moving_time_s=900, **workout)
    _add(uid, 5, FEB, name="Tempo", moving_time_s=2400)  # a run: not a preset
    _add(uid, 6, FEB, name="", moving_time_s=300, **workout)  # untitled: not a preset


def _rows(body: dict) -> list[tuple[str, str | None, int, int]]:
    return [(b["start"], b["preset"], b["count"], b["moving_time_s"]) for b in body["buckets"]]


async def test_totals_by_preset(client, auth_headers):
    _workouts()
    r = await client.get(TOTALS, headers=auth_headers, params={"by_preset": "true"})
    assert r.status_code == 200
    body = r.json()
    assert (body["by_preset"], body["by_sport"]) == (True, False)
    # Spelled as the presets are, in the presets' order within a period; the rest left out.
    assert _rows(body) == [
        ("2026-01-01", "Leg Day", 2, 3000),
        ("2026-02-01", "Back & Bis", 1, 600),
        ("2026-02-01", "Chest & Tris", 1, 900),
    ]
    assert body["total"]["count"] == 4
    assert all(b["sport_type"] is None for b in body["buckets"])

    plain = (await client.get(TOTALS, headers=auth_headers)).json()
    assert plain["by_preset"] is False and all(b["preset"] is None for b in plain["buckets"])


async def test_by_preset_follows_your_presets(client, auth_headers):
    _workouts()
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.name_presets = {"Workout": ["Leg day"], "Run": ["Tempo"]}
        s.add(user)
        s.commit()
    body = (await client.get(TOTALS, headers=auth_headers, params={"by_preset": "true"})).json()
    # By sport type (Run before Workout), each spelled as in the presets.
    assert _rows(body) == [("2026-01-01", "Leg day", 2, 3000), ("2026-02-01", "Tempo", 1, 2400)]

    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.name_presets = {}  # none at all: nothing counts
        s.add(user)
        s.commit()
    body = (await client.get(TOTALS, headers=auth_headers, params={"by_preset": "true"})).json()
    assert body["buckets"] == [] and body["total"]["count"] == 0


async def test_by_sport_and_by_preset_together_is_refused(client, auth_headers):
    params = {"by_sport": "true", "by_preset": "true"}
    r = await client.get(TOTALS, headers=auth_headers, params=params)
    assert r.status_code == 422 and "not both" in r.json()["detail"]


async def test_preset_filter_on_list_count_and_totals(client, auth_headers):
    _workouts()
    params = {"preset": ["leg day", "Chest & Tris"]}  # case doesn't count here either
    listed = (await client.get(LIST, headers=auth_headers, params=params)).json()
    assert sorted(a["strava_id"] for a in listed["items"]) == [1, 2, 4]
    counted = (await client.get(COUNT, headers=auth_headers, params=params)).json()
    assert counted == {"count": 3, "by_sport_type": {"Workout": 3}}
    totals = (await client.get(TOTALS, headers=auth_headers, params=params)).json()
    assert totals["total"]["count"] == 3
    # Not a preset of yours: it still matches by name.
    listed = (await client.get(LIST, headers=auth_headers, params={"preset": "Tempo"})).json()
    assert [a["strava_id"] for a in listed["items"]] == [5]


def test_one_rule_for_what_counts_as_a_preset():
    """presets.key in Python and workout_key in SQL normalize names the same way."""
    assert presets.key("  Leg\tDAY  ") == "leg day"
    assert presets.key("Back  &  Bis") == "back & bis"


# --- The Totals page -----------------------------------------------------------------------


def _legend(page: str) -> list[tuple[str, str, str]]:
    legend = page.split('<ul class="legend"', 1)[1].split("</ul>", 1)[0]
    return re.findall(
        r'<li><span class="swatch ([\w-]+)" aria-hidden="true"></span>'
        r'(?:<svg[^>]*><use [^>]*#([\w-]+)"/></svg>)?([^<]+)</li>',
        legend,
    )


@pytest.fixture
async def page_user(client):
    await signup(client)
    _workouts()
    return client


async def test_totals_page_split_by_preset(page_user):
    r = await page_user.get("/totals?split=preset&span=all")
    assert r.status_code == 200
    page = r.text
    # Moving time unless chosen otherwise: these workouts have no distance.
    assert '<option value="time" selected>Moving time</option>' in page
    assert "Moving time per month, by preset." in page
    assert "Only activities renamed with a preset or named like one count." in page
    # Coloured in the presets' order (so Planks & Abs, unused here, keeps slot 1 to itself).
    assert _legend(page) == [
        ("s2", "curl", "Back &amp; Bis"),
        ("s3", "bench", "Chest &amp; Tris"),
        ("s4", "squat", "Leg Day"),
    ]
    assert 'aria-label="Presets"' in page and "Moving time by preset, as a table" in page
    # The sums cover the preset workouts only (four of six activities).
    stats = page.split('<dl class="stats">', 1)[1].split("</dl>", 1)[0]
    assert "<dd>4</dd>" in stats
    assert '<option value="preset" selected>Preset</option>' in page


async def test_totals_page_one_preset_and_no_presets(page_user):
    page = (await page_user.get("/totals?preset=Leg+Day&span=all")).text
    assert "Moving time" not in page.split('<p class="muted">', 1)[1].split("</p>", 1)[0]
    assert "Distance per month, Leg Day only." in page
    assert '<ul class="legend"' not in page  # plain bars
    assert '<option value="Leg Day" selected>Leg Day</option>' in page

    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.name_presets = {}
        s.add(user)
        s.commit()
    page = (await page_user.get("/totals?split=preset&span=all")).text
    assert "You have no name presets" in page
    assert '<select name="preset">' not in page


async def test_a_blank_preset_never_matches_untitled_activities(client, auth_headers):
    _workouts()  # 6 is untitled
    for blank in ("", " "):
        listed = (await client.get(LIST, headers=auth_headers, params={"preset": blank})).json()
        assert listed["total"] == 6  # a blank filter is no filter
        params = {"preset": [blank, "Leg Day"]}
        listed = (await client.get(LIST, headers=auth_headers, params=params)).json()
        assert sorted(a["strava_id"] for a in listed["items"]) == [1, 2]
    # Even past the API: an empty name is never a preset.
    from app.core.db import get_async_session
    from app.services.activities import ActivityFilters, count_activities

    async for session in get_async_session():
        counted = await count_activities(session, _user_id(), ActivityFilters(presets=("",)))
        assert counted.count == 0


async def test_a_preset_named_other_keeps_its_own_colour(page_user):
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.name_presets = {"Workout": ["Other", "Leg Day"]}
        s.add(user)
        s.commit()
    _add(_user_id(), 20, JAN, name="Other", sport_type="Workout", moving_time_s=500)
    page = (await page_user.get("/totals?split=preset&span=all")).text
    assert [(css, name) for css, _, name in _legend(page)] == [("s1", "Other"), ("s2", "Leg Day")]
    assert 'class="s-other"' not in page
