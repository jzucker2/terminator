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
        self.unreachable: set[str] = set()  # addresses that can't be connected to

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in self.unreachable:
            raise httpx.ConnectError("Network is unreachable")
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
        "::7f00:1",  # IPv4-compatible (deprecated) 127.0.0.1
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
    assert (checked.url.host, checked.addresses) == ("hooks.example.com", [PUBLIC_IP])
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
    assert webhooks.target("http://127.0.0.1:8847/api").addresses == ["127.0.0.1"]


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
        (
            None,
            httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
            "Its TLS certificate isn't valid (expired, self-signed, or for another host).",
        ),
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


async def test_an_unreachable_address_falls_back_to_the_next(client, receiver, queue):
    """Without IPv6 (as in Docker by default), a host's IPv6 address can't be reached: the next
    address it has is tried, never twice once a request went out."""
    receiver.dns["hooks.example.com"] = ["2606:4700:4700::1111", PUBLIC_IP]
    receiver.unreachable = {"2606:4700:4700::1111"}
    await signup(client)
    hook = await _add_hook(client)
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    (request,) = receiver.requests
    assert request.url.host == PUBLIC_IP
    assert _hook_row(hook["id"]).last_status == 200
    receiver.unreachable.add(PUBLIC_IP)  # none reachable: a failure, retried
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    assert _hook_row(hook["id"]).last_error == "Couldn't connect (ConnectError)."


async def test_an_international_host_name_goes_to_tls_in_ascii(client, receiver, queue):
    receiver.dns["xn--bcher-kva.example"] = [PUBLIC_IP]
    await signup(client)
    hook = await _add_hook(client, "https://bücher.example/in")
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    (request,) = receiver.requests
    assert request.extensions["sni_hostname"] == "xn--bcher-kva.example"
    assert request.headers["Host"] == "xn--bcher-kva.example"


def test_an_attempt_on_a_webhook_removed_meanwhile_is_just_skipped():
    with sync_session() as s:
        webhooks._record(s, uuid.uuid4(), 200, None)  # no row: no error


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
    assert "missing" not in sent["activity"]  # the API's, worked out per request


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


def test_retrying_a_failed_lookup_doesnt_send_its_webhook_again():
    """A failed lookup retried by hand (Admin > Jobs > Retry failed requeues it, same id) must
    not release its webhook, already sent, a second time."""
    from app.worker.queue import enqueue

    q = Queue("hooks", connection=fakeredis.FakeRedis(), is_async=True)
    enqueue(q, _fails_once, job_id="weather-a1")
    enqueue(q, _count, job_id="webhook-h1-a1", after=["weather-a1"])
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert Job.fetch("weather-a1", connection=q.connection).get_status() == "failed"
    assert _SENT == [1]
    q.failed_job_registry.requeue("weather-a1")
    SimpleWorker([q], connection=q.connection).work(burst=True)
    assert Job.fetch("weather-a1", connection=q.connection).get_status() == "finished"
    assert _SENT == [1]


_SENT: list[int] = []
_FAILED: list[bool] = []


def _fails_once() -> None:
    if not _FAILED:
        _FAILED.append(True)
        raise RuntimeError("source down")


def _count() -> None:
    _SENT.append(1)


async def test_settings_shows_the_last_delivery_in_the_servers_time_zone(
    client, receiver, monkeypatch
):
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(get_settings(), "timezone", ZoneInfo("America/New_York"))
    await signup(client)
    hook = await _add_hook(client)
    with sync_session() as s:
        row = s.get(Webhook, uuid.UUID(hook["id"]))
        assert row is not None
        row.last_attempt_at = datetime(2026, 12, 9, 1, 30, tzinfo=UTC)
        s.add(row)
        s.commit()
    page = (await client.get("/settings")).text
    assert "delivered</span> 2026-12-08 20:30" in page  # 01:30 UTC is 20:30 the day before


# --- https, the payload's version, pausing ---------------------------------------------


def test_public_addresses_need_https(receiver, monkeypatch):
    with pytest.raises(webhooks.WebhookError, match="must use https"):
        webhooks.target("http://hooks.example.com/in")
    assert webhooks.target("https://hooks.example.com/in").addresses == [PUBLIC_IP]
    # Plain http only stays on a private network, which the server must allow.
    monkeypatch.setattr(get_settings(), "webhooks_allow_private", True)
    assert webhooks.target("http://192.168.1.5:8123/api/webhook/x").addresses == ["192.168.1.5"]
    with pytest.raises(webhooks.WebhookError, match="must use https"):
        webhooks.target("http://hooks.example.com/in")


async def test_the_payload_has_a_version(client, receiver, queue):
    await signup(client)
    hook = await _add_hook(client)
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    assert receiver.bodies()[0]["version"] == webhooks.PAYLOAD_VERSION == 1


_STRAVA_IDS = iter(range(1000, 10**6))


def _deliver(hook_id: str, event: str = webhooks.ACTIVITY_CREATED, **kwargs) -> str:
    """A delivery's attempt (last by default), for a new activity unless it's a ping."""
    with sync_session() as s:
        activity = None
        if event != webhooks.PING:
            activity = _add(_user_id(), next(_STRAVA_IDS), None)
        try:
            return webhooks.deliver(s, uuid.UUID(hook_id), event, "d", activity, **kwargs)
        except webhooks.DeliveryError:
            return "failed"


async def test_a_webhook_is_paused_after_deliveries_keep_failing(client, receiver, queue):
    await signup(client)
    hook = await _add_hook(client)
    receiver.status = 503
    # Attempts with retries left, and tests, don't count; a success resets the count.
    assert _deliver(hook["id"], last_attempt=False) == "failed"
    assert _deliver(hook["id"], webhooks.PING) == "failed"
    assert _hook_row(hook["id"]).failed_deliveries == 0
    for _ in range(webhooks.PAUSE_AFTER - 1):
        _deliver(hook["id"])
    receiver.status = 200
    assert _deliver(hook["id"]) == "sent"
    assert _hook_row(hook["id"]).failed_deliveries == 0

    receiver.status = 503
    for _ in range(webhooks.PAUSE_AFTER):
        assert _deliver(hook["id"]) == "failed"
    row = _hook_row(hook["id"])
    assert row.paused_at is not None and row.failed_deliveries == webhooks.PAUSE_AFTER

    # Paused: new activities don't queue deliveries, queued ones aren't sent, tests still are.
    sent = len(receiver.requests)
    with sync_session() as s:
        assert webhooks.ids_for(s, _user_id()) == []
    assert _deliver(hook["id"]) == "paused"
    assert len(receiver.requests) == sent
    receiver.status = 200
    assert _deliver(hook["id"], webhooks.PING) == "sent"
    assert _hook_row(hook["id"]).paused_at is not None  # a test doesn't resume it

    headers = await _api_headers(client)
    listed = (await client.get(HOOKS, headers=headers)).json()[0]
    assert listed["paused_at"] and listed["failed_deliveries"] == 0  # the test succeeded
    page = (await client.get("/settings")).text
    assert "paused</span>" in page and f"/settings/webhooks/{hook['id']}/resume" in page

    r = await client.post(f"{HOOKS}/{hook['id']}/resume", headers=headers)
    assert r.status_code == 200 and r.json()["paused_at"] is None
    with sync_session() as s:
        assert webhooks.ids_for(s, _user_id()) == [uuid.UUID(hook["id"])]
    assert (await client.post(f"{HOOKS}/{uuid.uuid4()}/resume", headers=headers)).status_code == 404


async def test_resume_from_the_settings_page(client, receiver):
    await signup(client)
    hook = await _add_hook(client)
    with sync_session() as s:
        row = s.get(Webhook, uuid.UUID(hook["id"]))
        assert row is not None
        row.paused_at, row.failed_deliveries = row.created_at, webhooks.PAUSE_AFTER
        s.add(row)
        s.commit()
    path = f"/settings/webhooks/{hook['id']}/resume"
    assert (await client.post(path, data={})).status_code == 403  # no CSRF token
    r = await client.post(path, data={"csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=webhook_resumed#webhooks"
    row = _hook_row(hook["id"])
    assert (row.paused_at, row.failed_deliveries) == (None, 0)


async def test_only_a_deliverys_last_attempt_counts(client, receiver):
    """With a real (async) queue: RQ counts retries down, so the job knows its last attempt."""
    from rq import Retry

    from app.worker.queue import enqueue

    await signup(client)
    hook = await _add_hook(client)
    receiver.status = 500
    q = Queue("hooks", connection=fakeredis.FakeRedis(), is_async=True)
    activity = _add(_user_id(), 1, None)
    args = (hook["id"], webhooks.ACTIVITY_CREATED, "d1", str(activity))
    enqueue(q, followups.send_webhook, *args, retry=Retry(max=1))
    worker = SimpleWorker([q], connection=q.connection)
    worker.work(burst=True, max_jobs=1)  # first attempt: a retry is left
    assert len(receiver.requests) == 1 and _hook_row(hook["id"]).failed_deliveries == 0
    worker.work(burst=True)  # the retry, the last attempt
    assert len(receiver.requests) == 2 and _hook_row(hook["id"]).failed_deliveries == 1


async def test_parallel_adds_cant_pass_the_cap(client, receiver, monkeypatch):
    """Adds at the same moment all counting the webhooks before any is stored would each pass
    the cap: counting and adding hold the user's row, so they go one at a time."""
    import asyncio

    monkeypatch.setattr(webhooks, "MAX_PER_USER", 2)
    await signup(client)
    headers = await _api_headers(client)
    results = await asyncio.gather(
        *(
            client.post(HOOKS, json={"url": f"https://hooks.example.com/{i}"}, headers=headers)
            for i in range(6)
        )
    )
    assert sorted(r.status_code for r in results) == [201, 201, 400, 400, 400, 400]
    assert len((await client.get(HOOKS, headers=headers)).json()) == 2


async def test_the_cap_on_the_settings_page(client, receiver, monkeypatch):
    monkeypatch.setattr(webhooks, "MAX_PER_USER", 1)
    await signup(client)
    await _add_hook(client)
    r = await client.post(
        "/settings/webhooks",
        data={"url": "https://hooks.example.com/2", "csrf": csrf(client)},
    )
    assert r.status_code == 400 and "up to 1 webhooks" in r.text


def test_every_rq_status_is_known():
    """A status RQ adds must be put in ACTIVE_STATUSES (it will still run) or not, on
    purpose: one missed would let enqueue_once and enqueue_unless_active start a second job."""
    from rq.job import JobStatus

    from app.services import jobs as job_service
    from app.worker.queue import ACTIVE_STATUSES

    done = {JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED}
    not_yet = {JobStatus.CREATED}  # being built, before it's enqueued
    assert set(JobStatus) == ACTIVE_STATUSES | done | not_yet
    assert {s.value for s in ACTIVE_STATUSES} - {"started"} == job_service._WAITING


async def test_a_receiver_cant_hold_the_worker(client, receiver, monkeypatch):
    """httpx's timeout is per read, so a receiver answering a byte every few seconds could keep
    a delivery going for the job's whole timeout. Each delivery has DELIVERY_LIMIT_S in all,
    RQ's own alarm, and the attempt is recorded as failed. A real worker runs it here."""
    monkeypatch.setattr(webhooks, "DELIVERY_LIMIT_S", 1)
    monkeypatch.setattr(followups, "WEBHOOK_RETRY", None)  # one attempt
    await signup(client)
    hook = await _add_hook(client)

    def trickle(request: httpx.Request) -> httpx.Response:
        time.sleep(5)  # stands in for a slow drip of response bytes
        return httpx.Response(200)

    monkeypatch.setattr(receiver, "handle", trickle)
    q = Queue("hooks", connection=fakeredis.FakeRedis(), is_async=True)
    assert followups.queue_webhook(q, uuid.UUID(hook["id"]), _user_id(), None)
    job = Job.fetch(followups.webhook_job_id(uuid.UUID(hook["id"]), None), connection=q.connection)
    assert job.timeout == 1
    started = time.monotonic()
    SimpleWorker([q], connection=q.connection).work(burst=True, max_jobs=1)
    assert time.monotonic() - started < 4  # stopped at the limit, not after the answer
    row = _hook_row(hook["id"])
    assert row.last_error == "No complete answer within 1 seconds." and row.last_status is None


# --- The switch for everyone -----------------------------------------------------------


async def test_a_superuser_can_turn_webhooks_off_for_everyone(client, receiver, queue):
    from tests.test_web import make_superuser

    await signup(client)
    hook = await _add_hook(client)
    headers = await _api_headers(client)
    assert (await client.get("/api/v1/admin/webhooks", headers=headers)).status_code == 403
    make_superuser()
    assert (await client.get("/api/v1/admin/webhooks", headers=headers)).json() == {"enabled": True}
    r = await client.patch("/api/v1/admin/webhooks", json={"enabled": False}, headers=headers)
    assert r.json() == {"enabled": False}

    # Off: new activities queue nothing, queued deliveries and tests send nothing, and none
    # of it counts towards pausing.
    from app.core import time as server_time

    uid = _user_id()
    activity = _add(uid, 1, server_time.now() - timedelta(hours=1))
    followups.new_activities(uid, [activity])
    assert queue.connection.exists(f"rq:job:webhook-{hook['id']}-{activity}") == 0
    assert _deliver(hook["id"]) == "off"
    r = await client.post(f"{HOOKS}/{hook['id']}/test", headers=headers)
    assert r.status_code == 202
    assert receiver.requests == [] and _hook_row(hook["id"]).failed_deliveries == 0
    settings_page = (await client.get("/settings")).text
    assert "An admin turned webhooks off for everyone" in settings_page
    assert "off (turned off by an admin)" in settings_page

    # Back on (from the Admin page): deliveries go again.
    assert 'action="/admin/webhooks"' in (await client.get("/admin")).text
    assert (await client.post("/admin/webhooks", data={"enabled": "true"})).status_code == 403
    r = await client.post("/admin/webhooks", data={"enabled": "true", "csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=webhooks_saved#webhooks"
    assert _deliver(hook["id"]) == "sent"
    assert "An admin turned webhooks off" not in (await client.get("/settings")).text


async def test_deliveries_count_what_happened(client, receiver, queue):
    from app.core import counters
    from tests.test_counters import count

    await signup(client)
    hook = await _add_hook(client)
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))
    receiver.status = 500
    await client.post(f"{HOOKS}/{hook['id']}/test", headers=await _api_headers(client))

    def n(result: str) -> int:
        return count(queue.connection, counters.WEBHOOK_DELIVERIES, result=result)

    assert (n("sent"), n("failed"), n("error")) == (1, 1, 0)
