from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.core.security import create_token, decrypt
from app.models import Activity, StravaAccount
from app.services import strava
from tests.fakes import ATHLETE_ID, FakeStrava, make_activity


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(activities=[make_activity(1, days_ago=3), make_activity(2, days_ago=1)])
    monkeypatch.setattr(strava, "new_client", f)
    return f


async def _link(client, auth_headers, fake) -> dict:
    r = await client.get("/api/v1/strava/connect", headers=auth_headers)
    url = r.json()["authorization_url"]
    state = url.split("state=")[1]
    r = await client.get(
        "/api/v1/strava/callback", params={"code": "abc", "state": state, "scope": "read"}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def test_connect_and_callback_links_account_and_syncs(client, auth_headers, fake):
    body = await _link(client, auth_headers, fake)
    assert body["athlete_id"] == ATHLETE_ID

    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        assert account.access_token_enc != "access-1"  # encrypted at rest
        assert decrypt(account.access_token_enc) == "access-1"

    # The callback queues a full sync; the test queue runs it inline.
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["status"] == "finished"
    assert r.json()["result"]["synced"] == 2

    r = await client.get("/api/v1/strava/activities", headers=auth_headers)
    page = r.json()
    assert page["total"] == 2
    assert page["items"][0]["strava_id"] == 2  # newest first
    assert page["items"][0]["distance_m"] == pytest.approx(10012.5)
    assert page["items"][0]["sport_type"] == "Run"


async def test_callback_rejects_bad_state(client, fake):
    r = await client.get("/api/v1/strava/callback", params={"code": "x", "state": "bogus"})
    assert r.status_code == 400


async def test_callback_rejects_access_token_as_state(client, auth_headers, fake):
    access = auth_headers["Authorization"].removeprefix("Bearer ")
    r = await client.get("/api/v1/strava/callback", params={"code": "x", "state": access})
    assert r.status_code == 400


async def test_incremental_sync_is_idempotent(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    fake.activities.append(make_activity(1, days_ago=3, name="Renamed"))
    r = await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert r.status_code == 202
    last_call = [c for c in fake.calls if c[0] == "get_activities"][-1]
    assert last_call[1]["after"] is not None  # incremental

    with sync_session() as s:
        rows = s.exec(select(Activity).order_by(Activity.strava_id)).all()
        assert [r.strava_id for r in rows] == [1, 2]
        assert rows[0].name == "Renamed"


async def test_expired_token_is_refreshed(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        account.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        s.add(account)
        s.commit()

    await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert any(c[0] == "refresh" for c in fake.calls)
    assert fake.access_token == "access-2"
    with sync_session() as s:
        assert decrypt(s.exec(select(StravaAccount)).one().refresh_token_enc) == "refresh-2"


async def test_sync_without_account_404(client, auth_headers):
    r = await client.post("/api/v1/strava/sync", headers=auth_headers)
    assert r.status_code == 404


async def test_jobs_are_private(client, auth_headers, fake):
    body = await _link(client, auth_headers, fake)
    await client.post(
        "/api/v1/auth/register", json={"email": "other@example.com", "password": "otherpass123"}
    )
    r = await client.post(
        "/api/v1/auth/login", data={"username": "other@example.com", "password": "otherpass123"}
    )
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=other)
    assert r.status_code == 404


async def test_unlink(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    r = await client.delete("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 204
    assert ("deauthorize", None) in fake.calls
    r = await client.get("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 404


async def test_webhook_verify_and_event(client, auth_headers, fake):
    r = await client.get(
        "/api/v1/strava/webhook",
        params={"hub.mode": "subscribe", "hub.challenge": "xyz", "hub.verify_token": "verify-me"},
    )
    assert r.json() == {"hub.challenge": "xyz"}
    r = await client.get(
        "/api/v1/strava/webhook",
        params={"hub.mode": "subscribe", "hub.challenge": "xyz", "hub.verify_token": "nope"},
    )
    assert r.status_code == 403

    await _link(client, auth_headers, fake)
    event = {
        "object_type": "activity",
        "aspect_type": "create",
        "object_id": 555,
        "owner_id": ATHLETE_ID,
        "subscription_id": 1,
        "event_time": 1700000000,
    }
    r = await client.post("/api/v1/strava/webhook", json=event)
    assert r.status_code == 200
    with sync_session() as s:
        assert s.exec(select(Activity).where(Activity.strava_id == 555)).one().name == (
            "From webhook"
        )


def test_state_token_type_is_checked():
    import uuid

    from app.core.security import InvalidTokenError, decode_token

    token = create_token(uuid.uuid4(), "strava_state", timedelta(minutes=1))
    with pytest.raises(InvalidTokenError):
        decode_token(token, "access")
