"""A measurement's change against about a week and a month ago: the server against every case
in measurement_change_cases.json (which the iOS app copies, to work them out the same way from
its cache), and the Measurements page showing them."""

import json
import math
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import select

from app.core.db import get_async_session, sync_session
from app.models import AppleHealthMeasurement, User
from app.models.apple_health import MeasurementGoal, MeasurementKind
from app.services import apple_health
from tests.test_web import signup

CASES_FILE = Path(__file__).with_name("measurement_change_cases.json")
CASES = json.loads(CASES_FILE.read_text())["cases"]
CLOSE = 1e-6


def _same(found: apple_health.ChangeOver | None, expected: dict | None) -> bool:
    if found is None or expected is None:
        return found is None and expected is None
    percent_ok = (
        found.percent is None
        if expected["percent"] is None
        else found.percent is not None
        and math.isclose(found.percent, expected["percent"], abs_tol=CLOSE)
    )
    return (
        math.isclose(found.amount, expected["amount"], abs_tol=CLOSE)
        and percent_ok
        and found.verdict == expected["verdict"]
        and found.days == expected["days"]
    )


@pytest.mark.no_database
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["note"][:50])
def test_change_over(case):
    kind = MeasurementKind(case["kind"])
    earlier = [(date.fromisoformat(d), v) for d, v in case["earlier"]]
    for name, back in apple_health.LOOKBACKS.items():
        found = apple_health.change_over(
            kind, case["goal"], case["value"], date.fromisoformat(case["day"]), earlier, back
        )
        assert _same(found, case[name]), (name, found)


@pytest.mark.no_database
def test_the_shared_cases_file():
    """ASCII (so it copies into the app unchanged), each note once, the lookbacks it states
    the server's, and every goal, null and a gap among the cases."""
    raw = CASES_FILE.read_bytes()
    assert raw.isascii()
    about = json.loads(raw)["about"]
    for back in apple_health.LOOKBACKS.values():
        assert f"{back.days} days back, at most {back.most}" in about
    notes = [c["note"] for c in CASES]
    assert len(notes) == len(set(notes))
    keys = {"note", "kind", "goal", "day", "value", "earlier", "week", "month"}
    for case in CASES:
        assert set(case) == keys
        days = [date.fromisoformat(d) for d, _ in case["earlier"]]
        assert days == sorted(days, reverse=True)  # newest first
    assert {c["goal"] for c in CASES} == {*(g.value for g in MeasurementGoal), None}
    assert any(c["week"] is None for c in CASES) and any(c["month"] is None for c in CASES)
    assert any(c["week"] and c["week"]["days"] != 7 for c in CASES)  # a gap


# --- The Measurements page -----------------------------------------------------------------


def _weigh(user: uuid.UUID, when: datetime, kg: float) -> None:
    with sync_session() as s:
        s.add(
            AppleHealthMeasurement(
                user_id=user,
                kind="weight",
                value=kg,
                measured_at=when,
                source="health",
                sample_id=f"w-{when.isoformat()}",
            )
        )
        s.commit()


async def test_the_page_shows_a_week_and_a_month_back(client, clock):
    clock(datetime(2026, 12, 18, 20, tzinfo=UTC))
    await signup(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        # In Los Angeles, the 18th's 06:30 weigh-in is 14:30 UTC, and a week back's is the
        # 11th's local morning; a UTC day would put a late one on the wrong day.
        user.time_zone = "America/Los_Angeles"
        user.measurement_goals = {"weight": "lose"}
        s.add(user)
        s.commit()
        user_id = user.id
    _weigh(user_id, datetime(2026, 12, 18, 14, 30, tzinfo=UTC), 79.2)
    _weigh(user_id, datetime(2026, 12, 17, 14, 30, tzinfo=UTC), 79.5)
    # The 11th at 23:00 in Los Angeles: the 12th in UTC.
    _weigh(user_id, datetime(2026, 12, 12, 7, 0, tzinfo=UTC), 80.0)
    _weigh(user_id, datetime(2026, 11, 10, 15, 0, tzinfo=UTC), 83.0)  # 38 days back

    page = (await client.get("/measurements?kind=weight")).text
    latest = page[page.index("<h2>Latest</h2>") : page.index("</table>")]
    assert "Over a week" in latest and "Over a month" in latest
    # The week: against the 11th's (its local day), 7 days back, so no span; toward the goal.
    assert '▼ 0.8 kg · 1.0%<span class="change-word"> (toward your goal)' in latest
    # The month: nothing on or before 18 Nov but 10 Nov, 38 days back: says so.
    assert '▼ 3.8 kg · 4.6%<span class="muted"> in 38 days</span>' in latest
    # The list has the same columns, each row against what's before it.
    listing = page[page.index("<h2>Latest</h2>") :][len(latest) :]
    assert listing.count("in 38 days") >= 1 and "Over a month" in listing

    # In UTC the 11th's 23:00 is the 12th, so a week back finds nothing within 10 days but
    # the 10 Nov one, too far: a dash.
    with sync_session() as s:
        user = s.get(User, user_id)
        user.time_zone = "UTC"
        s.add(user)
        s.commit()
    page = (await client.get("/measurements?kind=weight")).text
    latest = page[page.index("<h2>Latest</h2>") : page.index("</table>")]
    assert "▼ 0.8 kg" not in latest


async def test_changes_over_reaches_past_the_listed_ones(client, auth_headers, clock):
    """A listed one's week back can be older than anything listed (a page of the newest):
    found in the database, in one query."""
    clock(datetime(2026, 12, 18, 20, tzinfo=UTC))
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user_id = user.id
    for day, kg in ((18, 79.2), (11, 80.0)):
        _weigh(user_id, datetime(2026, 12, day, 8, tzinfo=UTC), kg)
    async for session in get_async_session():
        user = await session.get(User, user_id)
        newest = await apple_health.list_measurements(
            session, user_id, MeasurementKind.weight, limit=1
        )
        found = await apple_health.changes_over(session, user, MeasurementKind.weight, newest, UTC)
    assert len(newest) == 1
    assert found[0]["week"] is not None and found[0]["week"].days == 7
    assert found[0]["month"] is None


async def test_a_month_back_across_a_clock_change(client, auth_headers):
    """45 days back by the calendar in Los Angeles, from late on one day to early on the other,
    with the clock going back in between: over 46 days of elapsed time, still found."""
    zone = ZoneInfo("America/Los_Angeles")  # back an hour on 1 November 2026
    with sync_session() as s:
        user_id = s.exec(select(User)).one().id
    _weigh(user_id, datetime(2026, 12, 10, 23, 50, tzinfo=zone), 79.2)
    _weigh(user_id, datetime(2026, 10, 26, 0, 5, tzinfo=zone), 82.5)
    async for session in get_async_session():
        user = await session.get(User, user_id)
        newest = await apple_health.list_measurements(session, user_id, MeasurementKind.weight)
        found = await apple_health.changes_over(
            session, user, MeasurementKind.weight, newest[:1], zone
        )
    assert newest[0].measured_at - newest[1].measured_at > timedelta(days=46)
    assert found[0]["month"] is not None and found[0]["month"].days == 45
