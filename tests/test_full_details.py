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
    f = FakeStrava(activities=[make_activity(2, days_ago=1, name="Leg Day")])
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
    assert "Squats" in page and "Get full details" not in page and "Refresh details" in page
    stored = _activity(2)
    assert stored.details_fetched_at is not None and stored.raw["laps"][0]["name"] == "Lap 1"

    # A later sync (summaries again) keeps all of it, and still updates what it has.
    fake.activities = [make_activity(2, days_ago=1, name="Leg Day, heavy")]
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
