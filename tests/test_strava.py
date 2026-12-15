from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import create_token, decrypt
from app.models import ActivityWeather, StravaAccount, StravaActivity, StravaGear
from app.services import strava
from tests.fakes import ATHLETE_ID, FakeStrava, make_activity, make_gear

# The Strava webhook's address, with conftest's STRAVA_WEBHOOK_VERIFY_TOKEN.
WEBHOOK = "/api/v1/strava/webhook/test-webhook-token-0123"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(activities=[make_activity(1, days_ago=3), make_activity(2, days_ago=1)])
    monkeypatch.setattr(strava, "new_client", f)
    return f


async def _link(client, auth_headers, fake) -> dict:
    r = await client.get("/api/v1/strava/connect", headers=auth_headers)
    url = r.json()["authorization_url"]
    state = url.split("state=")[1]
    params = {"code": "abc", "state": state, "scope": "read,activity:read_all"}
    r = await client.get("/api/v1/strava/callback", params=params)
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


async def test_callback_rejects_missing_activity_scope(client, auth_headers, fake):
    r = await client.get("/api/v1/strava/connect", headers=auth_headers)
    state = r.json()["authorization_url"].split("state=")[1]
    r = await client.get(
        "/api/v1/strava/callback", params={"code": "abc", "state": state, "scope": "read"}
    )
    assert r.status_code == 400
    assert not any(c[0] == "exchange" for c in fake.calls)  # never swapped the code
    with sync_session() as s:
        assert s.exec(select(StravaAccount)).first() is None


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
        rows = s.exec(select(StravaActivity).order_by(StravaActivity.strava_id)).all()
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


def strava_rows() -> dict[str, int]:
    """How many rows of Strava data are stored: activities, their weather, gear."""
    with sync_session() as s:
        return {
            name: len(s.exec(select(table)).all())
            for name, table in (
                ("activities", StravaActivity),
                ("weather", ActivityWeather),
                ("gear", StravaGear),
            )
        }


def add_weather() -> None:
    """Weather for one stored activity, as a follow-up would store it."""
    with sync_session() as s:
        activity = s.exec(select(StravaActivity)).first()
        assert activity is not None
        s.add(
            ActivityWeather(
                activity_id=activity.id, station_id="KXYZ", observed_at=datetime.now(UTC), raw={}
            )
        )
        s.commit()


def with_gear(fake: FakeStrava, *ids: int) -> None:
    """The fake's activities become `ids`, all with one pair of shoes (so syncs store gear)."""
    fake.activities = [make_activity(i, days_ago=n + 1, gear_id="g1") for n, i in enumerate(ids)]
    fake.gear = {"g1": make_gear("g1")}


async def test_unlink(client, auth_headers, fake):
    with_gear(fake, 1, 2)
    await _link(client, auth_headers, fake)
    add_weather()
    assert strava_rows() == {"activities": 2, "weather": 1, "gear": 1}
    r = await client.delete("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 204
    assert ("deauthorize", "access-1") in fake.calls
    r = await client.get("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 404
    # Strava's API Policy: revoking access deletes everything we hold from Strava.
    assert strava_rows() == {"activities": 0, "weather": 0, "gear": 0}


async def test_unlink_deletes_only_that_users_data(client, auth_headers, fake):
    with_gear(fake, 1, 2)
    await _link(client, auth_headers, fake)
    other = await _register(client, "second@example.com")
    fake.athlete_id = 111
    with_gear(fake, 9, 10)
    await _link(client, other, fake)
    assert strava_rows()["activities"] == 4
    assert (await client.delete("/api/v1/strava/account", headers=auth_headers)).status_code == 204
    r = await client.get("/api/v1/strava/activities", headers=other)
    assert r.json()["total"] == 2
    assert strava_rows() == {"activities": 2, "weather": 0, "gear": 1}


async def test_webhook_verify_and_event(client, auth_headers, fake):
    r = await client.get(
        WEBHOOK,
        params={
            "hub.mode": "subscribe",
            "hub.challenge": "xyz",
            "hub.verify_token": "test-webhook-token-0123",
        },
    )
    assert r.json() == {"hub.challenge": "xyz"}
    r = await client.get(
        WEBHOOK,
        params={"hub.mode": "subscribe", "hub.challenge": "xyz", "hub.verify_token": "nope"},
    )
    assert r.status_code == 403

    await _link(client, auth_headers, fake)
    event = {
        "updates": {},
        "object_type": "activity",
        "aspect_type": "create",
        "object_id": 555,
        "owner_id": ATHLETE_ID,
        "subscription_id": 1,
        "event_time": 1700000000,
    }
    r = await client.post(WEBHOOK, json=event)
    assert r.status_code == 200
    with sync_session() as s:
        assert s.exec(select(StravaActivity).where(StravaActivity.strava_id == 555)).one().name == (
            "From webhook"
        )


def test_state_token_type_is_checked():
    import uuid

    from app.core.security import InvalidTokenError, decode_token

    token = create_token(uuid.uuid4(), "strava_state", timedelta(minutes=1))
    with pytest.raises(InvalidTokenError):
        decode_token(token, "access")


# --- Regression tests for review findings ---------------------------------------------


async def _register(client, email: str) -> dict[str, str]:
    await client.post("/api/v1/auth/register", json={"email": email, "password": "password-123"})
    r = await client.post(
        "/api/v1/auth/login", data={"username": email, "password": "password-123"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _expire_token() -> None:
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        account.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        s.add(account)
        s.commit()


async def test_refresh_uses_token_another_worker_already_refreshed(client, auth_headers, fake):
    """Strava kills the old refresh token on refresh, so a worker holding a stale copy
    must pick up the fresh token rather than refreshing again."""
    await _link(client, auth_headers, fake)
    _expire_token()
    with sync_session() as stale_session, sync_session() as other_worker:
        stale = stale_session.exec(select(StravaAccount)).one()  # loaded while expired
        strava.authed_client(other_worker, other_worker.exec(select(StravaAccount)).one())
        assert fake.refresh_count == 1
        strava.authed_client(stale_session, stale)
        assert fake.refresh_count == 1  # did not refresh again with the dead token
        assert fake.access_token == "access-2"


async def test_relinked_athlete_moves_activities_to_new_user(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    r = await client.delete("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 204

    other = await _register(client, "second@example.com")
    await _link(client, other, fake)
    r = await client.get("/api/v1/strava/activities", headers=other)
    assert r.json()["total"] == 2
    r = await client.get("/api/v1/strava/activities", headers=auth_headers)
    assert r.json()["total"] == 0


async def test_linking_a_different_athlete_drops_old_activities(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    fake.athlete_id = 111
    fake.activities = [make_activity(9, days_ago=1)]
    await _link(client, auth_headers, fake)
    r = await client.get("/api/v1/strava/activities", headers=auth_headers)
    assert [a["strava_id"] for a in r.json()["items"]] == [9]


async def test_failed_backfill_is_finished_by_next_sync(client, auth_headers, fake):
    fake.fail_after = 1  # first full sync dies after storing one activity
    body = await _link(client, auth_headers, fake)
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["status"] == "failed"

    fake.fail_after = None
    await client.post("/api/v1/strava/sync", headers=auth_headers)
    last_call = [c for c in fake.calls if c[0] == "get_activities"][-1]
    assert last_call[1]["after"] is None  # still a full sync, not "since newest row"
    r = await client.get("/api/v1/strava/activities", headers=auth_headers)
    assert r.json()["total"] == 2

    await client.post("/api/v1/strava/sync", headers=auth_headers)
    last_call = [c for c in fake.calls if c[0] == "get_activities"][-1]
    assert last_call[1]["after"] is not None  # incremental once a sync completed


async def test_unlink_refreshes_expired_token_before_revoking(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    _expire_token()
    r = await client.delete("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 204
    assert ("deauthorize", "access-2") in fake.calls


async def test_unlink_keeps_account_when_strava_fails(client, auth_headers, fake):
    from stravalib import exc

    await _link(client, auth_headers, fake)
    fake.deauthorize_error = exc.Fault("503 Service Unavailable")
    r = await client.delete("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 502
    r = await client.get("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 200
    assert strava_rows()["activities"] == 2  # nothing deleted either


async def test_unlink_succeeds_when_grant_already_revoked(client, auth_headers, fake):
    from stravalib import exc

    await _link(client, auth_headers, fake)
    fake.deauthorize_error = exc.AccessUnauthorized("Unauthorized")
    r = await client.delete("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 204


def _event(**overrides):
    return {
        "object_type": "activity",
        "aspect_type": "delete",
        "object_id": 1,
        "owner_id": ATHLETE_ID,
        "subscription_id": 1,
        "event_time": 1700000000,
        "updates": {},
        **overrides,
    }


async def test_webhook_delete_needs_strava_confirmation(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    await client.post(WEBHOOK, json=_event(object_id=1))
    r = await client.get("/api/v1/strava/activities", headers=auth_headers)
    assert r.json()["total"] == 2  # forged: Strava still has activity 1

    fake.missing.add(1)
    await client.post(WEBHOOK, json=_event(object_id=1))
    r = await client.get("/api/v1/strava/activities", headers=auth_headers)
    assert r.json()["total"] == 1


async def test_webhook_event_for_an_activity_strava_no_longer_has(client, auth_headers, fake):
    """Deleted (or made private) right after the event: done, not failed, so not retried."""
    from app.worker import jobs

    await _link(client, auth_headers, fake)
    fake.missing.add(777)
    result = jobs.handle_strava_event(_event(aspect_type="create", object_id=777))
    assert result["object_id"] == 777
    with sync_session() as s:
        assert s.exec(select(StravaActivity).where(StravaActivity.strava_id == 777)).first() is None


async def test_webhook_deauth_needs_strava_confirmation(client, auth_headers, fake):
    with_gear(fake, 1, 2)
    await _link(client, auth_headers, fake)
    deauth = _event(
        object_type="athlete",
        aspect_type="update",
        object_id=ATHLETE_ID,
        updates={"authorized": "false"},
    )
    await client.post(WEBHOOK, json=deauth)
    r = await client.get("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 200  # forged: our token still works
    assert strava_rows()["activities"] == 2

    fake.revoked = True
    _expire_token()
    await client.post(WEBHOOK, json=deauth)
    r = await client.get("/api/v1/strava/account", headers=auth_headers)
    assert r.status_code == 404
    assert strava_rows() == {"activities": 0, "weather": 0, "gear": 0}


async def test_webhook_rejects_other_subscriptions(client, fake, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "strava_webhook_subscription_id", 42)
    r = await client.post(WEBHOOK, json=_event(subscription_id=7))
    assert r.status_code == 403
    r = await client.post(WEBHOOK, json=_event(subscription_id=42))
    assert r.status_code == 200


async def test_webhook_needs_the_token_in_its_address(client, auth_headers, fake):
    """Strava doesn't sign events, so the token in the address is what keeps others from
    sending them: anything else is a 404, checked before the body (and nothing is queued)."""
    await _link(client, auth_headers, fake)
    fake.calls.clear()
    create = _event(aspect_type="create", object_id=555)
    hub = {"hub.mode": "subscribe", "hub.challenge": "xyz"}
    token = {"hub.verify_token": "test-webhook-token-0123"}
    for path in (
        "/api/v1/strava/webhook/wrong-token-wrong-token",
        "/api/v1/strava/webhook/test-webhook-token-012",
        "/api/v1/strava/webhook/test-webhook-token-01234",
    ):
        assert (await client.get(path, params=hub | token)).status_code == 404
        assert (await client.post(path, json=create)).status_code == 404
        assert (await client.post(path, json={"not": "an event"})).status_code == 404
    for path in ("/api/v1/strava/webhook", "/api/v1/strava/webhook/"):
        assert (await client.post(path, json=create)).status_code in (404, 405)
    assert fake.calls == []
    with sync_session() as s:
        assert s.exec(select(StravaActivity).where(StravaActivity.strava_id == 555)).all() == []
    assert (await client.post(WEBHOOK, json={"not": "an event"})).status_code == 422


async def test_sync_stops_if_account_is_relinked_midway(client, auth_headers, fake):
    """A sync that started for the old athlete must not write its rows back after the
    user switched athletes (which deletes the old athlete's activities)."""
    fake.activities = []
    await _link(client, auth_headers, fake)  # linked, nothing synced yet

    with sync_session() as s:
        before = s.exec(select(StravaAccount)).one()
        user_id, synced_before = before.user_id, before.last_synced_at

    def relink_during_sync():
        # Runs in the middle of get_activities, like a callback request would.
        with sync_session() as other:
            account = other.exec(select(StravaAccount)).one()
            account.athlete_id = 111
            other.add(account)
            other.commit()

    fake.activities = [make_activity(1), make_activity(2)]
    fake.on_activity = relink_during_sync
    with sync_session() as s:
        result = strava.sync_activities(s, user_id, full=True)

    assert "aborted" in result
    with sync_session() as s:
        assert s.exec(select(StravaActivity)).all() == []
        assert s.exec(select(StravaAccount)).one().last_synced_at == synced_before


async def test_sync_batch_takes_account_lock_before_activity_rows(client, auth_headers, fake):
    """Same lock order as relink (account row, then activities), so the two can't deadlock:
    while relink holds the account lock, a sync batch must wait without having locked any
    activity rows, and must then see the relink and write nothing."""
    import threading

    from sqlalchemy import text
    from stravalib.model import SummaryActivity

    await _link(client, auth_headers, fake)  # stores activities 1 and 2
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        link = (account.user_id, account.athlete_id)
        account_id = account.id

    outcome: list[str] = []

    def sync_batch():
        with sync_session() as s:
            acct = s.get(StravaAccount, account_id)
            try:
                strava.write_if_still_linked(
                    s, acct, link, [SummaryActivity.model_validate(make_activity(1))]
                )
                outcome.append("written")
            except strava.LinkChangedError:
                outcome.append("aborted")

    with sync_session() as relink:
        acct = relink.exec(
            select(StravaAccount).where(StravaAccount.id == account_id).with_for_update()
        ).one()
        worker = threading.Thread(target=sync_batch)
        worker.start()
        worker.join(timeout=1)
        assert worker.is_alive()  # blocked on the account lock
        relink.exec(text("SET LOCAL lock_timeout = '3s'"))
        # Would time out (a deadlock in production) if the batch had locked row 1 first.
        relink.exec(text("DELETE FROM strava_activities WHERE strava_id = 1"))
        acct.athlete_id = 111
        relink.add(acct)
        relink.commit()
    worker.join(timeout=5)
    assert outcome == ["aborted"]
    with sync_session() as s:
        assert s.exec(select(StravaActivity).where(StravaActivity.strava_id == 1)).first() is None


def test_new_client_turns_off_stravalib_auto_refresh(monkeypatch):
    # stravalib enables its own token refresh when these are in the environment. It would
    # refresh without storing Strava's new refresh token, so new_client must turn it off.
    monkeypatch.setenv("STRAVA_CLIENT_ID", "12345")
    monkeypatch.setenv("STRAVA_CLIENT_SECRET", "secret")
    client = strava.new_client("access")
    assert client.protocol.client_id is None
    assert client.protocol.client_secret is None
    assert client.protocol.refresh_token is None


async def test_new_activities_are_reported_once(client, auth_headers, fake, monkeypatch):
    from app.worker import followups, jobs

    heard: list[tuple] = []
    monkeypatch.setattr(followups, "new_activities", lambda u, ids: heard.append((u, ids)))
    body = await _link(client, auth_headers, fake)  # the first (full) sync: both are new
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["result"]["new"] == 2
    with sync_session() as s:
        rows = {a.strava_id: a for a in s.exec(select(StravaActivity))}
        user_id = s.exec(select(StravaAccount)).one().user_id
    assert heard == [(user_id, [rows[2].id, rows[1].id])]  # a full sync lists newest first

    # Seen again by the next sync (the overlap), they aren't new; a third one is.
    heard.clear()
    fake.activities.append(make_activity(3, days_ago=0))
    result = jobs.sync_strava_activities(str(user_id))
    assert (result["synced"], result["new"]) == (3, 1)
    with sync_session() as s:
        third = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 3)).one()
    assert heard == [(user_id, [third.id])]

    # A webhook "create" stores a new one; an "update" of it isn't new.
    heard.clear()
    event = {"object_type": "activity", "owner_id": ATHLETE_ID, "object_id": 4}
    jobs.handle_strava_event({**event, "aspect_type": "create"})
    jobs.handle_strava_event({**event, "aspect_type": "update"})
    assert len(heard) == 1 and len(heard[0][1]) == 1
    assert jobs.sync_strava_activities(str(user_id), full=True)["new"] == 0


async def test_syncs_events_and_new_activities_are_counted(
    client, auth_headers, fake, queue, monkeypatch
):
    from app.core import counters
    from app.worker import jobs
    from tests.test_counters import count

    redis = queue.connection
    await _link(client, auth_headers, fake)  # the first sync: full, both activities new
    assert count(redis, counters.STRAVA_SYNCS, kind="full", result="done") == 1
    assert count(redis, counters.ACTIVITIES_NEW) == 2
    with sync_session() as s:
        user_id = s.exec(select(StravaAccount)).one().user_id
    fake.activities.append(make_activity(3, days_ago=0))
    jobs.sync_strava_activities(str(user_id))
    assert count(redis, counters.STRAVA_SYNCS, kind="incremental", result="done") == 1
    assert count(redis, counters.ACTIVITIES_NEW) == 3

    jobs.handle_strava_event(_event(aspect_type="create", object_id=4))
    jobs.handle_strava_event(_event(aspect_type="delete", object_id=4))
    jobs.handle_strava_event(_event(object_type="mystery", aspect_type="poke"))
    assert count(redis, counters.ACTIVITIES_NEW) == 4

    def events(object_type: str, aspect: str, result: str = "handled") -> int:
        return count(
            redis, counters.STRAVA_EVENTS, object_type=object_type, aspect=aspect, result=result
        )

    assert (events("activity", "create"), events("activity", "delete")) == (1, 1)
    assert events("other", "other") == 1  # never the raw values: they'd be new time series

    def down(*args, **kwargs):
        raise RuntimeError("database blinked")

    monkeypatch.setattr(strava, "sync_activities", down)
    with pytest.raises(RuntimeError):
        jobs.sync_strava_activities(str(user_id))
    assert count(redis, counters.STRAVA_SYNCS, kind="incremental", result="error") == 1
    # Until a sync has completed, every sync is full, asked for or not: so is its failure.
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        account.last_synced_at = None
        s.add(account)
        s.commit()
    with pytest.raises(RuntimeError):
        jobs.sync_strava_activities(str(user_id))
    assert count(redis, counters.STRAVA_SYNCS, kind="full", result="error") == 1


async def test_when_the_server_last_heard_from_strava(
    client, auth_headers, fake, clock, monkeypatch
):
    """GET /strava/account says when the last sync completed and, with the webhook, when
    Strava last sent an event about you: for the app's "nothing today yet" (none recorded, or
    Strava hasn't said)."""
    from app.worker import jobs

    await _link(client, auth_headers, fake)
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert account["last_synced_at"] is not None  # linking ran a sync
    assert (account["last_event_at"], account["webhook"]) == (None, True)

    clock(datetime(2026, 12, 15, 9, 30, tzinfo=UTC))
    jobs.handle_strava_event(_event(aspect_type="create", object_id=555))
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert account["last_event_at"].startswith("2026-12-15T09:30:00")

    # Another athlete's event doesn't touch it; without the webhook, the app is told so.
    clock(datetime(2026, 12, 15, 10, 0, tzinfo=UTC))
    jobs.handle_strava_event(_event(owner_id=ATHLETE_ID + 1, object_id=556))
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert account["last_event_at"].startswith("2026-12-15T09:30:00")
    monkeypatch.setattr(get_settings(), "strava_webhook_enabled", False)
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert account["webhook"] is False


async def test_linking_another_athlete_forgets_the_last_event(client, auth_headers, fake, clock):
    """Bugbot on #63: `last_event_at` was the old athlete's after linking a different one. The
    same athlete linked again (new consent) keeps it."""
    from app.worker import jobs

    await _link(client, auth_headers, fake)
    clock(datetime(2026, 12, 15, 9, 30, tzinfo=UTC))
    jobs.handle_strava_event(_event(aspect_type="create", object_id=555))
    await _link(client, auth_headers, fake)  # the same athlete again
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert account["last_event_at"] is not None
    # Bugbot again: nor before its first sync completes (`last_synced_at` still null).
    with sync_session() as s:
        acct = s.exec(select(StravaAccount)).one()
        acct.last_synced_at = None
        s.add(acct)
        s.commit()
    fake.activities = []  # so the sync that linking queues has nothing to page through
    await _link(client, auth_headers, fake)
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert account["last_event_at"] is not None
    fake.athlete_id = 111
    await _link(client, auth_headers, fake)
    account = (await client.get("/api/v1/strava/account", headers=auth_headers)).json()
    assert (account["athlete_id"], account["last_event_at"]) == (111, None)
