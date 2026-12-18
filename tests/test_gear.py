"""Strava gear: fetched by the sync job, read from the local database by /gear."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import select
from stravalib import exc

from app.core.db import sync_session
from app.models import StravaAccount, StravaActivity, StravaGear
from app.models.strava import GearKind, gear_kind
from app.services import strava
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_strava import WEBHOOK, _event, _link, _register
from tests.test_web import make_superuser

GEAR = "/api/v1/gear"
ACTIVITIES = "/api/v1/activities"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=30, gear_id="g1"),
            make_activity(2, days_ago=20, gear_id="g1"),
            make_activity(3, days_ago=2, gear_id="g2", distance=5000.0),
            make_activity(4, days_ago=1, sport_type="Yoga", type="Yoga"),
        ]
    )
    f.gear = {"g1": make_gear("g1", name="Old pair"), "g2": make_gear("g2", primary=True)}
    monkeypatch.setattr(strava, "new_client", f)
    return f


def _window_after_everything() -> None:
    """Make the next incremental sync's window start after every activity, so it lists none
    (and deletes none: Strava still has them)."""
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        account.last_synced_at = datetime.now(UTC) + timedelta(days=8)
        s.add(account)
        s.commit()


def _gear_calls(fake: FakeStrava) -> list[str]:
    return [c[1] for c in fake.calls if c[0] == "get_gear"]


def test_gear_kind_from_id_prefix():
    assert gear_kind("g123") is GearKind.shoe
    assert gear_kind("b123") is GearKind.bike
    assert gear_kind("x123") is GearKind.other


async def test_sync_stores_gear_and_usage(client, auth_headers, fake):
    body = await _link(client, auth_headers, fake)
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["result"]["gear"] == 2

    r = await client.get(GEAR, headers=auth_headers)
    assert r.status_code == 200
    items = r.json()
    assert [g["strava_id"] for g in items] == ["g2", "g1"]  # most recently used first
    g1 = items[1]
    assert g1["kind"] == "shoe"
    assert g1["name"] == "Old pair"
    assert g1["distance_m"] == pytest.approx(719053.0)  # Strava's total
    assert g1["activity_count"] == 2
    assert g1["activity_distance_m"] == pytest.approx(2 * 10012.5)  # from our activities
    assert g1["first_used_at"] < g1["last_used_at"]
    assert g1["fetched_at"] is not None

    r = await client.get(f"{GEAR}/g2", headers=auth_headers)
    assert r.json()["primary"] is True
    assert r.json()["activity_count"] == 1

    r = await client.get(ACTIVITIES, headers=auth_headers, params={"gear_id": "g1"})
    assert {a["gear_id"] for a in r.json()["items"]} == {"g1"}


async def test_kind_filter(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    r = await client.get(GEAR, headers=auth_headers, params={"kind": "bike"})
    assert r.json() == []
    r = await client.get(GEAR, headers=auth_headers, params={"kind": "shoe"})
    assert len(r.json()) == 2


async def test_activity_gear_filters(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    r = await client.get(f"{ACTIVITIES}/count", headers=auth_headers, params={"gear_id": "g1"})
    assert r.json()["count"] == 2
    r = await client.get(f"{ACTIVITIES}/count", headers=auth_headers, params={"gear_id": "none"})
    assert r.json()["by_sport_type"] == {"Yoga": 1}
    r = await client.get(
        f"{ACTIVITIES}/count", headers=auth_headers, params={"gear_id": ["g2", "none"]}
    )
    assert r.json()["count"] == 2
    r = await client.get(
        f"{ACTIVITIES}/totals", headers=auth_headers, params={"gear_id": "g2", "period": "year"}
    )
    assert r.json()["total"]["distance_m"] == pytest.approx(5000.0)


async def test_incremental_sync_fetches_only_gear_it_saw(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    fake.calls.clear()
    # The next sync sees only a new activity with g2.
    fake.activities = [make_activity(5, days_ago=0, gear_id="g2")]
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert _gear_calls(fake) == ["g2"]


async def test_full_sync_refetches_all_gear(client, auth_headers, fake):
    make_superuser()  # full syncs are theirs only
    await _link(client, auth_headers, fake)
    fake.calls.clear()
    fake.gear["g1"]["name"] = "Renamed"
    await client.post("/api/v1/strava/sync", headers=auth_headers, params={"full": "true"})
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]
    r = await client.get(f"{GEAR}/g1", headers=auth_headers)
    assert r.json()["name"] == "Renamed"


async def test_unfetched_gear_is_fetched_by_next_sync(client, auth_headers, fake):
    # Like activities stored before gear existed here: gear_id set, no strava_gear row.
    await _link(client, auth_headers, fake)
    with sync_session() as s:
        for g in s.exec(select(StravaGear)).all():
            s.delete(g)
        s.commit()
    fake.calls.clear()  # the incremental sync sees nothing new
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]


async def test_gear_failures_do_not_fail_the_sync(client, auth_headers, fake):
    fake.gear_error = exc.Fault("500 Server Error")
    body = await _link(client, auth_headers, fake)
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["status"] == "finished"
    assert r.json()["result"] == {**r.json()["result"], "synced": 4, "gear": 0}
    r = await client.get(GEAR, headers=auth_headers)
    assert r.json() == []

    # Both failed, so the next sync retries both.
    fake.gear_error = None
    fake.calls.clear()
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]


async def test_gear_deleted_in_strava_is_recorded_not_retried(client, auth_headers, fake):
    make_superuser()  # full syncs are theirs only
    await _link(client, auth_headers, fake)
    del fake.gear["g1"]
    await client.post("/api/v1/strava/sync", headers=auth_headers, params={"full": "true"})
    r = await client.get(f"{GEAR}/g1", headers=auth_headers)
    g1 = r.json()
    assert g1["deleted_in_strava"] is True
    assert g1["name"] == "Old pair"  # details from before are kept
    assert g1["activity_count"] == 2
    r = await client.get(f"{GEAR}/g2", headers=auth_headers)
    assert r.json()["deleted_in_strava"] is False

    # Not asked for again while none of its activities change.
    fake.activities = []
    fake.calls.clear()
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert _gear_calls(fake) == []


async def test_gear_never_found_is_stored_as_deleted(client, auth_headers, fake):
    del fake.gear["g1"]
    await _link(client, auth_headers, fake)
    r = await client.get(f"{GEAR}/g1", headers=auth_headers)
    assert r.json()["deleted_in_strava"] is True
    assert r.json()["name"] is None
    assert r.json()["kind"] == "shoe"


async def test_rate_limit_stops_gear_fetching(client, auth_headers, fake):
    fake.gear_error = exc.Fault("429 Client Error", response=SimpleNamespace(status_code=429))
    body = await _link(client, auth_headers, fake)
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["status"] == "finished"
    assert len(_gear_calls(fake)) == 1  # didn't go on to ask for g2


async def test_gear_is_private(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    other = await _register(client, "other@example.com")
    r = await client.get(GEAR, headers=other)
    assert r.json() == []
    r = await client.get(f"{GEAR}/g1", headers=other)
    assert r.status_code == 404


async def test_gear_requires_auth(client):
    r = await client.get(GEAR)
    assert r.status_code == 401


async def test_linking_a_different_athlete_drops_old_gear(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    fake.athlete_id = 111
    fake.activities = [make_activity(9, days_ago=1)]
    await _link(client, auth_headers, fake)
    r = await client.get(GEAR, headers=auth_headers)
    assert r.json() == []


async def test_webhook_update_refreshes_its_gear(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    # g2 is due a fetch (a new activity, refresh failed); the webhook must leave it alone.
    fake.activities = [make_activity(5, days_ago=0, gear_id="g2")]
    fake.gear_error = exc.Fault("500 Server Error")
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    fake.gear_error = None
    fake.calls.clear()
    fake.detail_extra = {"gear_id": "g1"}
    fake.gear["g1"]["distance"] = 800000.0
    r = await client.post(WEBHOOK, json=_event(aspect_type="update", object_id=1))
    assert r.status_code == 200
    assert _gear_calls(fake) == ["g1"]
    r = await client.get(f"{GEAR}/g1", headers=auth_headers)
    assert r.json()["distance_m"] == pytest.approx(800000.0)


async def test_activity_gear_id_comes_from_strava(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    with sync_session() as s:
        rows = s.exec(select(StravaActivity).order_by(StravaActivity.strava_id)).all()
        assert [r.gear_id for r in rows] == ["g1", "g1", "g2", None]
        assert rows[0].raw["gear_id"] == "g1"
        assert rows[0].start_date < datetime.now(UTC)


async def test_failed_refresh_of_stored_gear_is_retried(client, auth_headers, fake):
    await _link(client, auth_headers, fake)  # g1 and g2 stored
    # A new run with g1, but refreshing g1 fails.
    fake.activities.append(make_activity(5, days_ago=0, gear_id="g1"))
    fake.gear["g1"]["distance"] = 800000.0
    fake.gear_error = exc.Fault("500 Server Error")
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    r = await client.get(f"{GEAR}/g1", headers=auth_headers)
    assert r.json()["distance_m"] == pytest.approx(719053.0)  # stale

    # A later sync sees no activity with g1 (its window starts after them all), but still
    # retries it. (Strava still has them: emptying its list would delete them here.)
    fake.gear_error = None
    _window_after_everything()
    fake.calls.clear()
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    # g2's refresh failed too (its run, still on Strava, was listed again): both are retried.
    assert sorted(_gear_calls(fake)) == ["g1", "g2"]
    r = await client.get(f"{GEAR}/g1", headers=auth_headers)
    assert r.json()["distance_m"] == pytest.approx(800000.0)

    # Once fetched, it isn't fetched again until one of its activities changes.
    _window_after_everything()
    fake.calls.clear()
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert _gear_calls(fake) == []
