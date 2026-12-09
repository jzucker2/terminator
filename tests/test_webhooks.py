"""Outbound webhooks: adding them (and refusing private addresses), signed deliveries that go
to the checked address, the follow-up jobs that wait for weather and air quality, and the
Settings page. A fake receiver answers every request; nothing leaves the test."""

import hashlib
import hmac
import json
import time
import uuid
from datetime import timedelta

import fakeredis
import httpx
import pytest
from rq import Queue, SimpleWorker
from rq.job import Job

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import User, Webhook
from app.services import strava, webhooks
from app.worker import followups
from app.worker.queue import enqueue_unless_active
from tests.test_activities import _add, _user_id
from tests.test_conditions import (  # noqa: F401 (fixtures)
    NOW,
    START,
    WHERE,
    _opt_in,
    redis,
    sources,
)
from tests.test_web import _api_headers, csrf, signup

HOOKS = "/api/v1/webhooks"
PUBLIC_IP = "93.184.215.14"  # a public address (never contacted: the receiver is fake)


class Receiver:
    """The far end: records each request and answers with `status`."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.error: Exception | None = None
        # Host name -> what DNS answers.
        self.dns: dict[str, list[str]] = {"hooks.example.com": [PUBLIC_IP]}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        headers = {"Location": "https://elsewhere.example/"} if 300 <= self.status < 400 else {}
        return httpx.Response(self.status, headers=headers, text="ok")

    def resolve(self, host: str, port: int) -> list[str]:
        if host in self.dns:
            return self.dns[host]
        try:  # a literal address resolves to itself
            webhooks._public(host)
        except ValueError:
            raise OSError("no such host") from None
        return [host]

    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def receiver(monkeypatch, queue) -> Receiver:
    fake = Receiver()
    real = webhooks.new_client
    monkeypatch.setattr(
        webhooks, "new_client", lambda: real(transport=httpx.MockTransport(fake.handle))
    )
    monkeypatch.setattr(webhooks, "resolve", fake.resolve)
    monkeypatch.setattr(followups, "get_queue", lambda: queue)
    return fake


@pytest.fixture(autouse=True)
def no_strava(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("Strava was called")

    monkeypatch.setattr(strava, "new_client", refuse)


def _verify(secret: str, request: httpx.Request) -> bool:
    """What a receiver does with Terminator-Signature."""
    parts = dict(p.split("=", 1) for p in request.headers["Terminator-Signature"].split(","))
    signed = f"{parts['t']}.".encode() + request.content
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, parts["v1"]) and abs(time.time() - int(parts["t"])) < 300


async def _add_hook(client, url: str = "https://hooks.example.com/in?token=abc") -> dict:
    r = await client.post(HOOKS, json={"url": url}, headers=await _api_headers(client))
    assert r.status_code == 201, r.text
    return r.json()


def _hook_row(webhook_id: str) -> Webhook:
    with sync_session() as s:
        row = s.get(Webhook, uuid.UUID(webhook_id))
        assert row is not None
        return row


# --- Addresses -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.5",
        "192.168.1.20",
        "100.100.1.1",  # Tailscale (shared address space)
        "169.254.169.254",  # cloud metadata
        "0.0.0.0",  # noqa: S104
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "2002:c0a8:101::1",  # 6to4 of 192.168.1.1
        "224.0.0.1",
    ],
)
def test_private_addresses_are_refused(address):
    assert webhooks._public(address) is False


@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111", "64:ff9b::808:808"])
def test_public_addresses_are_allowed(address):
    assert webhooks._public(address) is True


def test_a_url_is_checked(receiver, monkeypatch):
    checked = webhooks.target("https://hooks.example.com/in")
    assert (checked.url.host, checked.address) == ("hooks.example.com", PUBLIC_IP)
    for bad, says in [
        ("ftp://hooks.example.com/", "https://"),
        ("hooks.example.com/in", "https://"),
        ("https://user:pw@hooks.example.com/", "credentials"),
        ("https://nowhere.example/", "Couldn't find"),
        ("http://127.0.0.1:8847/api", "private"),
        ("http://redis:6379/", "Couldn't find"),
    ]:
        with pytest.raises(webhooks.WebhookError, match=says):
            webhooks.target(bad)
    # Every address the name has must be public, not just the first.
    receiver.dns["sneaky.example"] = [PUBLIC_IP, "10.0.0.7"]
    with pytest.raises(webhooks.WebhookError, match="private"):
        webhooks.target("https://sneaky.example/")
    # Unless the server allows private addresses.
    monkeypatch.setattr(get_settings(), "webhooks_allow_private", True)
    assert webhooks.target("http://127.0.0.1:8847/api").address == "127.0.0.1"


# --- Managing webhooks -----------------------------------------------------------------


async def test_add_list_and_remove(client, receiver):
    await signup(client)
    headers = await _api_headers(client)
    created = await _add_hook(client)
    assert created["secret"].startswith("whsec_") and len(created["secret"]) > 40
    assert created["url"] == "https://hooks.example.com/in?token=abc"
    # Kept encrypted, and never shown again.
    assert created["secret"] not in _hook_row(created["id"]).secret_enc
    listed = (await client.get(HOOKS, headers=headers)).json()
    assert [w["id"] for w in listed] == [created["id"]] and "secret" not in listed[0]

    r = await client.post(HOOKS, json={"url": "http://192.168.1.5/"}, headers=headers)
    assert r.status_code == 400 and "private" in r.json()["detail"]

    assert (await client.delete(f"{HOOKS}/{created['id']}", headers=headers)).status_code == 204
    assert (await client.delete(f"{HOOKS}/{created['id']}", headers=headers)).status_code == 404
    assert (await client.get(HOOKS, headers=headers)).json() == []


async def test_at_most_ten_each(client, receiver, monkeypatch):
    monkeypatch.setattr(webhooks, "MAX_PER_USER", 2)
    await signup(client)
    await _add_hook(client)
    await _add_hook(client)
    r = await client.post(
        HOOKS, json={"url": "https://hooks.example.com/3"}, headers=await _api_headers(client)
    )
    assert r.status_code == 400 and "up to 2" in r.json()["detail"]


async def test_someone_elses_webhook_is_not_found(client, receiver, app):
    await signup(client)
    mine = await _add_hook(client)
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        await signup(other, "other@example.com")
        r = await other.post(
            "/api/v1/auth/login",
            data={"username": "other@example.com", "password": "hunter2hunter2"},
        )
        theirs = {"Authorization": f"Bearer {r.json()['access_token']}"}
        assert (await other.get(HOOKS, headers=theirs)).json() == []
        for method, path in [("DELETE", mine["id"]), ("POST", f"{mine['id']}/test")]:
            r = await other.request(method, f"{HOOKS}/{path}", headers=theirs)
            assert r.status_code == 404
    assert receiver.requests == []


# --- Deliveries ------------------------------------------------------------------------


async def test_a_test_delivery_is_signed_and_goes_to_the_checked_address(client, receiver, queue):
    await signup(client)
    hook = await _add_hook(client)
    r = await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    assert r.status_code == 202 and r.json()["status"] == "finished"

    (request,) = receiver.requests
    assert _verify(hook["secret"], request)
    assert not _verify("whsec_wrong", request)
    # Connected to the address that was checked, with the name kept for Host and TLS.
    assert request.url.host == PUBLIC_IP and request.url.path == "/in"
    assert request.url.params["token"] == "abc"
    assert request.headers["Host"] == "hooks.example.com"
    assert request.extensions["sni_hostname"] == "hooks.example.com"
    assert request.headers["Terminator-Event"] == "ping"
    assert request.headers["User-Agent"].startswith("terminator/")
    body = json.loads(request.content)
    assert body["event"] == "ping" and body["id"] == request.headers["Terminator-Delivery"]
    assert body["webhook_id"] == hook["id"] and "activity" not in body

    row = _hook_row(hook["id"])
    assert row.last_status == 200 and row.last_error is None and row.last_success_at


@pytest.mark.parametrize(
    ("status", "error", "says"),
    [
        (500, None, "Answered 500."),
        (302, None, "Answered 302, a redirect; webhooks don't follow them."),
        (None, httpx.ConnectTimeout("slow"), "No answer within 10 seconds."),
        (None, httpx.ConnectError("refused"), "Couldn't connect (ConnectError)."),
    ],
)
async def test_a_failed_delivery_is_recorded_and_retried(
    client, receiver, queue, status, error, says
):
    await signup(client)
    hook = await _add_hook(client)
    receiver.status, receiver.error = status or 200, error
    r = await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    # The test queue runs jobs inline and never retries; a worker retries this one.
    job = Job.fetch(r.json()["job_id"], connection=queue.connection)
    assert job.get_status() == "failed" and job.retries_left == followups.WEBHOOK_RETRY.max
    assert len(receiver.requests) == 1  # no redirect followed
    row = _hook_row(hook["id"])
    assert (row.last_status, row.last_error, row.last_success_at) == (status, says, None)
    assert "hooks.example.com" not in says and "token" not in says


async def test_a_host_that_moved_to_a_private_address_isnt_sent_to(client, receiver, queue):
    await signup(client)
    hook = await _add_hook(client)
    receiver.dns["hooks.example.com"] = ["10.0.0.9"]  # DNS changed since it was added
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    assert receiver.requests == []
    assert "private" in (_hook_row(hook["id"]).last_error or "")


async def test_nothing_is_sent_for_a_removed_webhook_or_a_deactivated_user(client, receiver):
    await signup(client)
    hook = await _add_hook(client)
    hook_id = uuid.UUID(hook["id"])
    with sync_session() as s:
        user = s.get(User, _user_id())
        assert user is not None
        user.is_active = False
        s.add(user)
        s.commit()
        assert webhooks.deliver(s, hook_id, webhooks.PING, "d1") == "inactive"
        s.delete(s.get(Webhook, hook_id))
        s.commit()
        assert webhooks.deliver(s, hook_id, webhooks.PING, "d2") == "gone"
    assert receiver.requests == []


# --- New activities --------------------------------------------------------------------


async def test_a_new_activity_is_sent_with_its_weather_and_air_quality(client, sources, receiver):
    await signup(client)
    hook = await _add_hook(client)
    _opt_in()
    uid = _user_id()
    outdoors = _add(uid, 1, START, **WHERE)
    indoors = _add(uid, 2, START, sport_type="WeightTraining")
    old = _add(uid, 3, NOW - timedelta(days=10), **WHERE)
    followups.new_activities(uid, [outdoors, indoors, old])

    by_activity = {b["activity"]["id"]: b for b in receiver.bodies()}
    assert set(by_activity) == {str(outdoors), str(indoors)}  # not the old one
    sent = by_activity[str(outdoors)]
    assert sent["event"] == "activity.created" and sent["activity"]["distance_m"] == 5000.0
    assert sent["weather"]["station_id"] == "KNYC"  # it waited for the lookups
    assert sent["air_quality"]["category"]  # as GET /activities/{id}/conditions gives it
    assert by_activity[str(indoors)]["weather"] is None  # nothing to look up indoors
    assert all(_verify(hook["secret"], r) for r in receiver.requests)
    assert "raw" not in sent["activity"]


async def test_webhooks_dont_need_weather_or_air_quality(client, receiver, monkeypatch):
    monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    monkeypatch.setattr(get_settings(), "airnow_api_key", None)
    await signup(client)
    await _add_hook(client)
    await _add_hook(client, "https://hooks.example.com/second")
    uid = _user_id()
    from app.core import time as server_time

    activity = _add(uid, 1, server_time.now() - timedelta(hours=1), **WHERE)
    followups.new_activities(uid, [activity])
    assert sorted(r.url.path for r in receiver.requests) == ["/in", "/second"]
    assert {b["weather"] for b in receiver.bodies()} == {None}


def test_a_delivery_waits_for_lookups_and_still_goes_if_they_fail():
    """With a real (async) queue: the webhook is deferred until each lookup ends, finished or
    failed, and isn't released early by one that's waiting for a retry."""
    q = Queue("hooks", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue_unless_active(q, "weather-a1", _fails)
    enqueue_unless_active(q, "air-quality-a1", _noop)
    hook = enqueue_unless_active(q, "webhook-h1-a1", _noop, after=["weather-a1", "air-quality-a1"])
    assert hook is not None and hook.get_status() == "deferred"
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert Job.fetch("weather-a1", connection=q.connection).get_status() == "failed"
    assert Job.fetch("webhook-h1-a1", connection=q.connection).get_status() == "finished"

    # A lookup with a retry left holds it back.
    from rq import Retry

    enqueue_unless_active(q, "weather-a2", _fails, retry=Retry(max=1, interval=3600))
    hook = enqueue_unless_active(q, "webhook-h1-a2", _noop, after=["weather-a2"])
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert Job.fetch("weather-a2", connection=q.connection).get_status() == "scheduled"
    assert hook is not None and hook.get_status() == "deferred"


def _fails() -> None:
    raise RuntimeError("source down")


def _noop() -> None:
    return None


# --- Settings page ---------------------------------------------------------------------


async def test_settings_page(client, receiver, queue):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'id="webhooks"' in page and "Add webhook" in page

    r = await client.post(
        "/settings/webhooks", data={"url": "http://localhost:8847/", "csrf": csrf(client)}
    )
    assert r.status_code == 400 and "private network" in r.text
    assert 'value="http://localhost:8847/"' in r.text  # kept, to fix

    r = await client.post(
        "/settings/webhooks",
        data={"url": "https://hooks.example.com/in", "description": "Zap", "csrf": csrf(client)},
    )
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    assert "won't be shown again" in r.text
    (row,) = (await client.get(HOOKS, headers=await _api_headers(client))).json()
    assert row["description"] == "Zap"
    page = (await client.get("/settings")).text
    assert "whsec_" not in page and "none yet" in page

    r = await client.post(f"/settings/webhooks/{row['id']}/test", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=webhook_test_queued#webhooks"
    assert len(receiver.requests) == 1
    assert "delivered" in (await client.get("/settings")).text

    r = await client.post(f"/settings/webhooks/{row['id']}/delete", data={})  # no CSRF token
    assert r.status_code == 403
    r = await client.post(f"/settings/webhooks/{row['id']}/delete", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=webhook_deleted#webhooks"
    assert (await client.get(HOOKS, headers=await _api_headers(client))).json() == []
