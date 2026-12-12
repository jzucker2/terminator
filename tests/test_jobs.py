"""GET /jobs: counts and recent jobs from RQ (fakeredis; the test queue runs jobs inline)."""

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from rq import Queue
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import User
from app.services import strava
from app.worker import jobs
from app.worker.queue import enqueue
from tests.fakes import FakeStrava
from tests.test_strava import WEBHOOK

URL = "/api/v1/jobs"


def noop() -> str:
    """A job function that isn't registered in JOB_KINDS."""
    return "ok"


def _user_id(email: str = "runner@example.com") -> uuid.UUID:
    with sync_session() as s:
        return s.exec(select(User).where(User.email == email)).one().id


def _make_superuser(email: str = "runner@example.com") -> None:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        user.is_superuser = True
        s.add(user)
        s.commit()


@pytest.fixture
def seeded(queue, auth_headers, monkeypatch) -> dict[str, str]:
    """Jobs for the logged-in user (finished, failed, queued, other), plus a system job."""
    monkeypatch.setattr(strava, "new_client", FakeStrava())
    uid = _user_id()
    # A sync for a user with no Strava account fails with LookupError.
    failed = enqueue(queue, jobs.sync_strava_activities, str(uid), user_id=uid)
    other = enqueue(queue, noop, user_id=uid)
    # Same queue name and Redis, but async, so the job stays queued.
    pending_q = Queue(queue.name, connection=queue.connection)
    queued = enqueue(pending_q, jobs.sync_strava_activities, str(uid), True, user_id=uid)
    system = enqueue(queue, noop)  # no owner, like a webhook event
    return {"failed": failed.id, "other": other.id, "queued": queued.id, "system": system.id}


async def test_requires_auth(client):
    r = await client.get(URL)
    assert r.status_code == 401


async def test_empty(client, auth_headers):
    r = await client.get(URL, headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 0
    assert body["items"] == []
    assert body["retention_s"] == 7 * 24 * 3600


async def test_summary_counts_own_jobs(client, auth_headers, seeded):
    body = (await client.get(URL, headers=auth_headers)).json()
    assert body["total"] == 3  # the system job isn't the user's
    assert body["by_status"] == {"failed": 1, "finished": 1, "queued": 1}
    assert body["by_source"] == {"strava": 2, "other": 1}
    assert body["by_kind"] == {"strava_sync": 2, "noop": 1}
    assert seeded["system"] not in {i["job_id"] for i in body["items"]}

    failed = next(i for i in body["items"] if i["job_id"] == seeded["failed"])
    assert failed["kind"] == "strava_sync"
    assert failed["error"].startswith("LookupError")
    assert failed["user_id"] == str(_user_id())
    assert failed["ended_at"]


async def test_items_newest_first_and_limited(client, auth_headers, seeded):
    body = (await client.get(URL, headers=auth_headers, params={"limit": 2})).json()
    assert body["total"] == 3  # totals ignore the limit
    assert [i["job_id"] for i in body["items"]] == [seeded["queued"], seeded["other"]]

    body = (await client.get(URL, headers=auth_headers, params={"limit": 0})).json()
    assert body["items"] == []
    assert body["total"] == 3


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"source": "strava"}, {"failed", "queued"}),
        ({"source": "other"}, {"other"}),
        ({"kind": "strava_sync"}, {"failed", "queued"}),
        ({"status": "failed"}, {"failed"}),
        ({"source": "strava", "status": "queued"}, {"queued"}),
        ({"kind": "nope"}, set()),
    ],
)
async def test_filters(client, auth_headers, seeded, params, expected):
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert {i["job_id"] for i in body["items"]} == {seeded[k] for k in expected}
    assert body["total"] == len(expected)


async def test_since_filter(client, auth_headers, seeded, monkeypatch):
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    body = (await client.get(URL, headers=auth_headers, params={"since": future})).json()
    assert body["total"] == 0
    # Naive values use TIMEZONE, which defaults to UTC.
    past = (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    body = (await client.get(URL, headers=auth_headers, params={"since": past})).json()
    assert body["total"] == 3

    # Same naive value read in New York (UTC-4/-5) is hours in the future.
    monkeypatch.setattr(get_settings(), "timezone", ZoneInfo("America/New_York"))
    body = (await client.get(URL, headers=auth_headers, params={"since": past})).json()
    assert body["total"] == 0


@pytest.mark.parametrize("params", [{"status": "bogus"}, {"limit": 101}, {"limit": -1}])
async def test_bad_params(client, auth_headers, params):
    r = await client.get(URL, headers=auth_headers, params=params)
    assert r.status_code == 422


async def test_all_users_needs_superuser(client, auth_headers, seeded):
    r = await client.get(URL, headers=auth_headers, params={"all_users": "true"})
    assert r.status_code == 403

    _make_superuser()
    body = (await client.get(URL, headers=auth_headers, params={"all_users": "true"})).json()
    assert body["total"] == 4
    system = next(i for i in body["items"] if i["job_id"] == seeded["system"])
    assert system["user_id"] is None


async def test_other_users_jobs_hidden(client, auth_headers, seeded):
    creds = {"email": "other@example.com", "password": "otherpass123"}
    await client.post("/api/v1/auth/register", json=creds)
    r = await client.post(
        "/api/v1/auth/login", data={"username": creds["email"], "password": creds["password"]}
    )
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    body = (await client.get(URL, headers=other)).json()
    assert body["total"] == 0


async def test_webhook_jobs_are_system_jobs(client, auth_headers, queue, monkeypatch):
    monkeypatch.setattr(strava, "new_client", FakeStrava())
    event = {
        "object_type": "activity",
        "aspect_type": "create",
        "object_id": 1,
        "owner_id": 42,  # no linked athlete, so the job does nothing
        "subscription_id": 1,
        "event_time": 1700000000,
    }
    r = await client.post(WEBHOOK, json=event)
    assert r.status_code == 200
    _make_superuser()
    body = (await client.get(URL, headers=auth_headers, params={"all_users": "true"})).json()
    assert body["by_kind"] == {"strava_webhook": 1}
    assert body["by_status"] == {"finished": 1}


async def test_a_linked_athletes_webhook_events_are_their_users(
    client, auth_headers, queue, monkeypatch
):
    """Recorded with the user's id, so they show among their jobs (GET /jobs, and Integrations,
    with the kind's title)."""
    from tests.test_strava import _link

    fake = FakeStrava()
    monkeypatch.setattr(strava, "new_client", fake)
    await _link(client, auth_headers, fake)
    event = {
        "object_type": "activity",
        "aspect_type": "create",
        "object_id": 777,
        "owner_id": fake.athlete_id,
        "subscription_id": 1,
        "event_time": 1700000000,
    }
    assert (await client.post(WEBHOOK, json=event)).status_code == 200
    body = (await client.get(URL, headers=auth_headers)).json()
    assert body["by_kind"].get("strava_webhook") == 1


async def test_integrations_shows_each_jobs_title(client, queue, monkeypatch):
    from tests.test_web import link_strava, signup

    monkeypatch.setattr(strava, "new_client", FakeStrava())
    await signup(client)
    await link_strava(client)  # its sync is one of the user's jobs
    page = (await client.get("/integrations")).text
    assert "<td>Strava syncs</td>" in page and "<td>strava_sync</td>" not in page


async def test_finished_jobs_kept_for_retention(client, auth_headers, queue, seeded):
    job = queue.fetch_job(seeded["other"])
    assert job.result_ttl == 7 * 24 * 3600
    assert queue.connection.ttl(job.key) > 500  # longer than RQ's default
