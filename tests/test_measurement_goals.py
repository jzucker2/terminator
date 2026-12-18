"""A goal per measurement kind (lose, gain, keep): kept in the user's preferences, judged
against each change since the measurement before (the same rule the phone app applies, with
each kind's keep_within), and shown on the Measurements page."""

from datetime import UTC, datetime

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.db import get_async_engine, sync_session
from app.models import User
from app.models.apple_health import KINDS, MeasurementGoal, MeasurementKind
from app.services import apple_health
from app.services.apple_health import AWAY, TOWARD
from tests.test_web import csrf, signup

API = "/api/v1"
NOW = datetime(2026, 12, 12, 9, tzinfo=UTC)
WEIGHT, WAIST, BODY_FAT = MeasurementKind.weight, MeasurementKind.waist, MeasurementKind.body_fat
LOSE, GAIN, KEEP = MeasurementGoal.lose, MeasurementGoal.gain, MeasurementGoal.keep


@pytest.fixture(autouse=True)
def _fixed_time(clock) -> None:
    clock(NOW.astimezone(get_settings().timezone))


# Each case: kind, goal, change (in the stored unit), what it reads as. docs/apple-health.md
# ("Goals") says the same, for the phone app to apply.
CASES = [
    (WEIGHT, None, -1.0, None),  # no goal: no judgement
    (WEIGHT, LOSE, -0.4, TOWARD),
    (WEIGHT, LOSE, 0.1, AWAY),  # any rise is away from losing
    (WEIGHT, LOSE, 0.0, None),  # nothing changed
    (WEIGHT, GAIN, 0.2, TOWARD),
    (WEIGHT, GAIN, -0.2, AWAY),
    (WEIGHT, KEEP, 0.5, TOWARD),  # within keep_within (0.5 kg), either way
    (WEIGHT, KEEP, -0.5, TOWARD),
    (WEIGHT, KEEP, 0.0, TOWARD),
    (WEIGHT, KEEP, 0.6, AWAY),
    (WEIGHT, KEEP, -0.6, AWAY),
    (WAIST, KEEP, 0.01, TOWARD),  # a centimetre
    (WAIST, KEEP, 0.015, AWAY),
    (BODY_FAT, KEEP, 0.18 - 0.175, TOWARD),  # half a point, however the floats come out
    (BODY_FAT, KEEP, 0.006, AWAY),
    (BODY_FAT, LOSE, -0.001, TOWARD),
]


@pytest.mark.no_database
@pytest.mark.parametrize(("kind", "goal", "change", "reads"), CASES)
def test_a_change_reads_as_toward_or_away(kind, goal, change, reads):
    assert apple_health.verdict(kind, goal, change) == reads


@pytest.mark.no_database
def test_a_change_has_its_amount_and_percentage():
    c = apple_health.change(WEIGHT, 80.0, 80.4, LOSE)
    assert (round(c.amount, 6), round(c.percent or 0, 3), c.verdict) == (-0.4, -0.498, TOWARD)
    assert apple_health.change(WEIGHT, 80.0, 0.0, None).percent is None


@pytest.mark.no_database
def test_every_kind_has_a_sensible_keep_within():
    for info in KINDS.values():
        assert 0 < info.keep_within < (info.high - info.low) / 10


async def test_goals_in_preferences_and_the_kinds(client, auth_headers):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert me["measurement_goals"] == {}  # none until picked

    async def patch(goals: object, status: int = 200) -> dict:
        r = await client.patch(
            f"{API}/users/me/preferences", json={"measurement_goals": goals}, headers=auth_headers
        )
        assert r.status_code == status, r.text
        return r.json()

    assert (await patch({"weight": "lose", "body_fat": "lose"}))["measurement_goals"] == {
        "weight": "lose",
        "body_fat": "lose",
    }
    # Merged: a kind given changes, the others stay; null removes one.
    assert (await patch({"waist": "keep", "body_fat": None}))["measurement_goals"] == {
        "weight": "lose",
        "waist": "keep",
    }
    r = await client.patch(
        f"{API}/users/me/preferences", json={"units": "imperial"}, headers=auth_headers
    )
    assert r.json()["measurement_goals"] == {"weight": "lose", "waist": "keep"}  # left out
    await patch({"weight": "shrink"}, 422)
    await patch({"steps": "gain"}, 422)  # not a measurement kind
    assert (await patch({}))["measurement_goals"] == {"weight": "lose", "waist": "keep"}

    kinds = (await client.get(f"{API}/apple-health/kinds", headers=auth_headers)).json()
    by_kind = {k["kind"]: k for k in kinds}
    assert by_kind["weight"]["keep_within"] == 0.5 and by_kind["body_fat"]["keep_within"] == 0.005


def _goals() -> dict[str, str]:
    with sync_session() as s:
        return s.exec(select(User)).one().measurement_goals


async def test_measurements_at_the_same_time_follow_the_lists_order(client):
    """Two measured at the same moment (one by hand as Apple Health sends one): the one before
    each is the next in the list (newest first, then by id), and Latest is the first listed,
    so Latest's change is the list's."""
    await signup(client)
    for value, when in (("80.0", "2026-12-01T08:00"), ("81.0", "2026-12-10T08:00")):
        await _add(client, "weight", value, when)
    await _add(client, "weight", "82.0", "2026-12-10T08:00")
    with sync_session() as s:
        user = s.exec(select(User)).one()
    async with AsyncSession(get_async_engine()) as session:
        rows = await apple_health.list_measurements(session, user.id, WEIGHT)
        listed = await apple_health.changes(session, user, WEIGHT, rows)
        latest = (await apple_health.latest(session, user.id))[WEIGHT]
        assert latest.id == rows[0].id
        # Each one alone (as Latest and a list's last row are) gets the change it has listed.
        for i, row in enumerate(rows):
            alone = (await apple_health.changes(session, user, WEIGHT, [row]))[0]
            assert alone == listed[i], i
    assert [c.amount if c else None for c in listed] == [
        rows[0].value - rows[1].value,
        rows[1].value - 80.0,
        None,
    ]


async def _add(client, kind: str, value: str, when: str) -> None:
    r = await client.post(
        "/measurements",
        data={"kind": kind, "value": value, "measured_at": when, "csrf": csrf(client)},
    )
    assert r.status_code == 303, r.text


async def test_settings_and_the_measurements_page(client):
    await signup(client)
    for value, when in (("81.0", "2026-10-01T08:00"), ("80.4", "2026-12-01T08:00")):
        await _add(client, "weight", value, when)
    await _add(client, "weight", "80.0", "2026-12-10T08:00")

    # Without a goal: the change, in neither colour, and a pointer to Settings.
    page = (await client.get("/measurements?kind=weight&days=30")).text
    assert "▼ 0.4 kg · 0.5%" in page and 'class="change "' in page
    assert "toward your goal" not in page and "/settings#measurement-goals" in page
    # The oldest one listed (the last 30 days) is compared with the one before it, outside them.
    assert "▼ 0.6 kg · 0.7%" in page

    settings = (await client.get("/settings")).text
    assert 'name="goal_weight"' in settings and 'name="goal_bmi"' in settings
    r = await client.post(
        "/settings/measurement-goals",
        data={"goal_weight": "gain", "goal_waist": "keep", "csrf": csrf(client)},
    )
    assert r.headers["location"] == "/settings?msg=measurement_goals_saved#measurement-goals"
    page = (await client.get("/measurements?kind=weight&days=30")).text
    assert 'class="change away"' in page and "(away from your goal)" in page
    r = await client.post(
        "/settings/measurement-goals", data={"goal_weight": "lose", "csrf": csrf(client)}
    )
    page = (await client.get("/measurements?kind=weight")).text
    assert 'class="change toward"' in page and "(toward your goal)" in page
    assert 'class="change away"' not in page
    assert _goals() == {"weight": "lose", "waist": "keep"}  # waist kept

    # A blank one removes it; anything else changes nothing.
    r = await client.post(
        "/settings/measurement-goals", data={"goal_waist": "", "csrf": csrf(client)}
    )
    r = await client.post(
        "/settings/measurement-goals", data={"goal_weight": "shrink", "csrf": csrf(client)}
    )
    assert r.headers["location"] == "/settings?msg=measurement_goals_invalid#measurement-goals"
    assert _goals() == {"weight": "lose"}

    # A change too small to show reads "No change": not judged for lose, kept for keep.
    await _add(client, "weight", "80.04", "2026-12-11T08:00")
    page = (await client.get("/measurements?kind=weight")).text
    assert '<span class="change ">No change</span>' in page
    await client.post(
        "/settings/measurement-goals", data={"goal_weight": "keep", "csrf": csrf(client)}
    )
    page = (await client.get("/measurements?kind=weight")).text
    assert '<span class="change toward">No change<span class="change-word">' in page
    await client.post(
        "/settings/measurement-goals", data={"goal_weight": "lose", "csrf": csrf(client)}
    )

    # Imperial: the change in pounds; body fat in percentage points.
    await client.post("/settings/preferences", data={"units": "imperial", "csrf": csrf(client)})
    await _add(client, "body_fat", "20", "2026-12-01T08:00")
    await _add(client, "body_fat", "19.5", "2026-12-10T08:00")
    page = (await client.get("/measurements?kind=body_fat")).text
    assert "▼ 0.5 pts · 2.5%" in page
    page = (await client.get("/measurements?kind=weight")).text
    assert "▼ 0.9 lb · 0.5%" in page  # 80.4 kg to 80.0, in pounds
