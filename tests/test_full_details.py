"""Full details: what only Strava's full activity has, fetched on request, kept through syncs."""

import pytest

from app.services import strava
from app.worker import jobs
from tests.fakes import FakeStrava, make_activity
from tests.test_rename import _activity
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    # Older than FOLLOWUP_MAX_AGE_DAYS, so its sync queues no details job: only buttons fetch.
    f = FakeStrava(activities=[make_activity(2, days_ago=10, name="Leg Day")])
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


async def test_gui_gets_full_details_and_syncs_keep_them(linked, fake):
    activity = _activity(2)
    assert activity.details_fetched_at is None  # syncs store summaries
    url = f"/activities/{activity.id}"
    page = (await linked.get(url)).text
    assert "Get full details from Strava" in page and "kcal" not in page

    fake.detail_extra = {
        "calories": 1234.4,
        "average_temp": 18,
        "perceived_exertion": 7,
        "description": "Squats",
        "laps": [{"id": 1, "name": "Lap 1"}],
    }
    r = await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    assert (r.status_code, r.headers["location"]) == (303, f"{url}?msg=details_fetched")
    page = (await linked.get(r.headers["location"])).text
    assert "<dt>Calories</dt><dd>1,234 kcal</dd>" in page
    assert "<dt>Temperature</dt><dd>18 °C</dd>" in page
    assert "<dt>Perceived exertion</dt><dd>7 / 10</dd>" in page
    assert "Squats" in page and "Get full details" not in page
    assert 'class="secondary-btn small">Refresh details from Strava</button>' in page
    stored = _activity(2)
    assert stored.details_fetched_at is not None and stored.raw["laps"][0]["name"] == "Lap 1"

    # A later sync (summaries again) keeps all of it, and still updates what it has.
    fake.activities = [make_activity(2, days_ago=10, name="Leg Day, heavy")]
    jobs.sync_strava_activities(str(activity.user_id), full=True)
    synced = _activity(2)
    assert (synced.name, synced.calories_kcal, synced.perceived_exertion) == (
        "Leg Day, heavy",
        pytest.approx(1234.4),
        7.0,
    )
    assert synced.details_fetched_at == stored.details_fetched_at
    assert synced.raw["description"] == "Squats" and synced.raw["laps"][0]["name"] == "Lap 1"
    assert synced.raw["name"] == "Leg Day, heavy"  # the summary's fields win
    assert "1,234 kcal" in (await linked.get(url)).text


async def test_temperature_follows_the_units(linked, fake):
    fake.detail_extra = {"average_temp": 20}
    url = f"/activities/{_activity(2).id}"
    await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    await linked.post("/settings/preferences", data={"units": "imperial", "csrf": csrf(linked)})
    assert "<dd>68 °F</dd>" in (await linked.get(url)).text


async def test_refreshed_details_replace_the_old(linked, fake):
    url = f"/activities/{_activity(2).id}"
    fake.detail_extra = {"calories": 500, "description": "Old words"}
    await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    fake.detail_extra = {"calories": 0}  # description deleted on Strava
    await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    stored = _activity(2)
    assert stored.calories_kcal == 0 and "description" not in stored.raw
    page = (await linked.get(url)).text
    assert "<dt>Calories</dt>" not in page and "Old words" not in page


async def test_gui_fetch_errors_and_csrf(linked, fake):
    url = f"/activities/{_activity(2).id}"
    assert (await linked.post(f"{url}/details")).status_code == 403
    fake.missing = {2}
    r = await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    assert r.headers["location"] == f"{url}?msg=edit_not_found"


async def test_api_fetch_details(linked, fake):
    r = await linked.post(
        f"{API}/auth/login", data={"username": "runner@example.com", "password": "hunter2hunter2"}
    )
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    fake.detail_extra = {"calories": 640.0}
    activity = _activity(2)
    r = await linked.post(f"{API}/activities/{activity.id}/fetch-details", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["calories_kcal"] == 640.0 and body["raw"]["calories"] == 640.0
    assert body["details_fetched_at"] is not None
    listed = (await linked.get(f"{API}/activities", headers=headers)).json()["items"]
    assert listed[0]["calories_kcal"] == 640.0


def test_migration_backfill_sql_reads_stored_payloads(linked):
    """The UPDATE in the calories migration, run on a stored detail payload."""
    import importlib.util
    from pathlib import Path
    from unittest import mock

    from sqlalchemy import text

    from app.core.db import sync_session

    path = next(Path("alembic/versions").glob("*_activity_full_details.py"))
    spec = importlib.util.spec_from_file_location("details_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with sync_session() as s:
        s.execute(
            text(
                "UPDATE strava_activities SET raw = raw || "
                '\'{"calories": 321.5, "average_temp": 9, "perceived_exertion": 4}\''
            )
        )
        s.commit()
        executed: list[str] = []
        with (
            mock.patch.object(module.op, "add_column"),
            mock.patch.object(module.op, "execute", side_effect=lambda sql: executed.append(sql)),
        ):
            module.upgrade()
        s.execute(text(executed[0]))
        s.commit()
    backfilled = _activity(2)
    assert backfilled.calories_kcal == pytest.approx(321.5)
    assert (backfilled.average_temp_c, backfilled.perceived_exertion) == (9.0, 4.0)
    assert backfilled.details_fetched_at is not None


SUMMARY_FIELDS = {
    "elev_high": 30.5,
    "elev_low": 2.1,
    "start_latlng": [40.7, -73.9],
    "end_latlng": [40.8, -73.95],
    "achievement_count": 2,
    "kudos_count": 4,
    "workout_type": 1,
}


async def test_summary_fields_are_columns_and_shown(client, monkeypatch):
    f = FakeStrava(activities=[make_activity(2, days_ago=1, name="Turkey Trot", **SUMMARY_FIELDS)])
    monkeypatch.setattr(strava, "new_client", f)
    await signup(client)
    await link_strava(client)
    a = _activity(2)
    assert (a.elev_high_m, a.elev_low_m) == (30.5, 2.1)
    assert (a.start_lat, a.start_lng, a.end_lat, a.end_lng) == (40.7, -73.9, 40.8, -73.95)
    assert (a.achievement_count, a.kudos_count, a.workout_type) == (2, 4, 1)
    assert a.device_name is None and a.description is None  # not in this summary
    page = (await client.get(f"/activities/{a.id}")).text
    assert (
        "<dt>Highest point</dt><dd>30 m</dd>" in page
        and "<dt>Lowest point</dt><dd>2 m</dd>" in page
    )
    assert "<dt>Kudos</dt><dd>4</dd>" in page and "<dt>Achievements</dt><dd>2</dd>" in page
    assert '<span class="tag">Race</span>' in page

    # Full details add the device and description; a sync whose summary lacks the device
    # keeps it, and one that has it updates it.
    f.detail_extra = {"device_name": "Garmin Forerunner 265", "description": "Pie after"}
    await client.post(f"/activities/{a.id}/details", data={"csrf": csrf(client)})
    assert (_activity(2).device_name, _activity(2).description) == (
        "Garmin Forerunner 265",
        "Pie after",
    )
    jobs.sync_strava_activities(str(a.user_id), full=True)
    assert _activity(2).device_name == "Garmin Forerunner 265"
    assert _activity(2).description == "Pie after"
    assert (
        "<dt>Device</dt><dd>Garmin Forerunner 265</dd>"
        in (await client.get(f"/activities/{a.id}")).text
    )
    f.activities = [make_activity(2, days_ago=1, device_name="Apple Watch", **SUMMARY_FIELDS)]
    jobs.sync_strava_activities(str(a.user_id), full=True)
    assert _activity(2).device_name == "Apple Watch"


def _run_migration_sql(name: str) -> str:
    import importlib.util
    from pathlib import Path
    from unittest import mock

    path = next(Path("alembic/versions").glob(f"*_{name}.py"))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    executed: list[str] = []
    with (
        mock.patch.object(module.op, "add_column"),
        mock.patch.object(module.op, "execute", side_effect=executed.append),
    ):
        module.upgrade()
    return executed[0]


def test_summary_fields_migration_backfills_from_raw(linked):
    import json

    from sqlalchemy import text

    from app.core.db import sync_session

    payload = json.dumps({**SUMMARY_FIELDS, "device_name": "Wahoo", "description": "Hi"})
    with sync_session() as s:
        s.execute(
            text("UPDATE strava_activities SET raw = raw || CAST(:p AS jsonb)"), {"p": payload}
        )
        s.execute(text(_run_migration_sql("activity_summary_fields")))
        s.commit()
    a = _activity(2)
    assert (a.elev_high_m, a.start_lat, a.end_lng, a.kudos_count) == (30.5, 40.7, -73.95, 4)
    assert (a.workout_type, a.device_name, a.description) == (1, "Wahoo", "Hi")
