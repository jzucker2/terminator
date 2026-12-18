"""Paging through long lists, for the phone app's longer syncs and charts: activities and
measurements by cursor (each page right after the last one's last row, so nothing is repeated
or skipped while rows are added or deleted, and rows sharing a time aren't split and lost),
daily totals by `until`."""

import base64
import json
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from app.core.db import sync_session
from app.models import AppleHealthDaily, AppleHealthMeasurement, StravaActivity
from app.services import paging
from tests.test_activities import _add, _user_id

API = "/api/v1"
T0 = datetime(2026, 12, 1, 8, tzinfo=UTC)


@pytest.mark.no_database
def test_cursors_go_both_ways_and_refuse_anything_else():
    row = uuid.uuid4()
    at = datetime(2026, 12, 1, 8, 0, 0, 123456, tzinfo=UTC)
    assert paging.decode(paging.encode(at, row)) == paging.Cursor(at, row)
    assert paging.decode(paging.encode(None, row)) == paging.Cursor(None, row)
    naive = paging.encode(at.replace(tzinfo=None), row)

    def made_up(data: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode()

    odd_ids = [made_up({"t": None, "id": value}) for value in (123, [1], {"a": 1}, None)]
    for bad in ("", "nope", "!!!", "e30", "W10", naive, paging.encode(at, row)[:-3], *odd_ids):
        with pytest.raises(paging.CursorError):
            paging.decode(bad)


# --- Activities --------------------------------------------------------------------------


def _activities() -> list[uuid.UUID]:
    """Seven activities: two starting at the same moment, and one without a start time."""
    user = _user_id()
    ids = [_add(user, i, T0 - timedelta(days=i)) for i in range(5)]
    ids.append(_add(user, 10, T0 - timedelta(days=2)))  # the same start as the third
    ids.append(_add(user, 11, None))
    return ids


async def _page(client, headers, path: str, **params) -> dict:
    r = await client.get(f"{API}{path}", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _all_by_cursor(client, headers, path="/activities", limit=2, **params) -> list[str]:
    seen, cursor = [], None
    while True:
        extra = {"cursor": cursor} if cursor else {}
        page = await _page(client, headers, path, limit=limit, **params, **extra)
        seen += [a["id"] for a in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return seen


async def test_activities_page_by_cursor_in_the_lists_order(client, auth_headers):
    _activities()
    whole = [a["id"] for a in (await _page(client, auth_headers, "/activities", limit=50))["items"]]
    assert len(whole) == 7
    # Every page size, the same list: ties (the same start) and no start time included.
    for limit in (1, 2, 3, 6, 7):
        assert await _all_by_cursor(client, auth_headers, limit=limit) == whole
    assert (await _page(client, auth_headers, "/activities", limit=7))["next_cursor"] is None
    # The older /strava/activities pages the same way, and filters carry on.
    assert await _all_by_cursor(client, auth_headers, "/strava/activities", limit=3) == whole
    runs = await _all_by_cursor(client, auth_headers, limit=2, sport_type="Run")
    assert runs == whole


async def test_activities_added_or_deleted_while_paging_dont_shift_the_rest(client, auth_headers):
    ids = _activities()
    first = await _page(client, auth_headers, "/activities", limit=2)
    shown = [a["id"] for a in first["items"]]
    # Meanwhile, a new activity arrives at the top (offset would show the second again) and
    # one not shown yet is deleted (offset would then skip one).
    _add(_user_id(), 99, T0 + timedelta(hours=1))
    with sync_session() as s:
        s.delete(s.get(StravaActivity, ids[2]))
        s.commit()
    seen, cursor = [], first["next_cursor"]
    while cursor:
        page = await _page(client, auth_headers, "/activities", limit=2, cursor=cursor)
        seen += [a["id"] for a in page["items"]]
        cursor = page["next_cursor"]
    expected = [str(i) for i in ids if i != ids[2]]
    assert sorted(shown + seen) == sorted(expected)  # each once, none skipped
    assert len(seen) == len(set(seen)) == 4


async def test_bad_cursors_and_cursor_with_offset_are_refused(client, auth_headers):
    _activities()
    cursor = (await _page(client, auth_headers, "/activities", limit=2))["next_cursor"]
    for params in ({"cursor": "nope"}, {"cursor": cursor, "offset": 2}):
        r = await client.get(f"{API}/activities", params=params, headers=auth_headers)
        assert r.status_code == 422, params
    r = await client.get(f"{API}/strava/activities?cursor=nope", headers=auth_headers)
    assert r.status_code == 422


# --- Measurements ------------------------------------------------------------------------


def _measurements() -> list[uuid.UUID]:
    """A scale's four readings at one moment, between a weight before and one after."""
    user = _user_id()
    rows = [AppleHealthMeasurement(user_id=user, kind="weight", value=71, measured_at=T0)]
    scale = T0 - timedelta(days=1)
    for kind, value in (("weight", 70), ("body_fat", 0.2), ("bmi", 22), ("lean_body_mass", 55)):
        rows.append(AppleHealthMeasurement(user_id=user, kind=kind, value=value, measured_at=scale))
    rows.append(
        AppleHealthMeasurement(user_id=user, kind="weight", value=69, measured_at=T0 - timedelta(2))
    )
    with sync_session() as s:
        for i, row in enumerate(rows):
            row.source, row.sample_id = "health", f"s{i}"
            s.add(row)
        s.commit()
        return [row.id for row in rows]


async def _measurement_pages(client, headers, url: str) -> tuple[list[str], int]:
    seen, pages = [], 0
    while url:
        r = await client.get(url, headers=headers)
        assert r.status_code == 200, r.text
        seen += [m["id"] for m in r.json()]
        pages += 1
        link = r.headers.get("link")
        if link is None:
            return seen, pages
        assert link.startswith("</api/v1/apple-health/measurements?") and link.endswith(
            '>; rel="next"'
        )
        url = link[1 : link.index(">")]
    return seen, pages


async def test_measurements_page_by_link_without_splitting_a_scales_readings(client, auth_headers):
    _measurements()
    r = await client.get(f"{API}/apple-health/measurements", headers=auth_headers)
    whole = [m["id"] for m in r.json()]
    assert len(whole) == 6 and "link" not in r.headers  # all on one page: no next
    # Pages of 2 end inside the scale's four (all at one moment): none lost, none repeated.
    for limit in (1, 2, 3, 5):
        url = f"{API}/apple-health/measurements?limit={limit}"
        seen, pages = await _measurement_pages(client, auth_headers, url)
        assert seen == whole and pages == -(-6 // limit)
    # The link keeps the request's filters.
    url = f"{API}/apple-health/measurements?kind=weight&limit=1"
    seen, _ = await _measurement_pages(client, auth_headers, url)
    assert len(seen) == 3
    r = await client.get(f"{API}/apple-health/measurements?cursor=nope", headers=auth_headers)
    assert r.status_code == 422
    # An activity's cursor (one without a time) isn't a measurement's.
    other = paging.encode(None, uuid.uuid4())
    r = await client.get(f"{API}/apple-health/measurements?cursor={other}", headers=auth_headers)
    assert r.status_code == 422


# --- Daily totals ------------------------------------------------------------------------


async def test_daily_totals_page_back_by_until_each_day_once(client, auth_headers):
    user = _user_id()
    days = [date(2026, 12, 10) - timedelta(days=i) for i in range(7)]
    with sync_session() as s:
        for i, day in enumerate(days):
            s.add(AppleHealthDaily(user_id=user, kind="steps", day=day, value=1000 + i))
            s.add(AppleHealthDaily(user_id=user, kind="flights_climbed", day=day, value=i))
        s.commit()
    seen, until = [], None
    while True:
        params = {"limit": 3, **({"until": until.isoformat()} if until else {})}
        page = await _page(client, auth_headers, "/apple-health/daily", **params)
        if not page:
            break
        # A page has whole days, every kind of each.
        assert all(d["steps"] is not None and d["flights_climbed"] is not None for d in page)
        seen += [d["day"] for d in page]
        until = date.fromisoformat(page[-1]["day"]) - timedelta(days=1)
    assert seen == [d.isoformat() for d in days]
