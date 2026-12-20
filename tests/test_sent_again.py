"""Webhooks, API keys and invites sent again with the same `client_id` (an answer lost to a
timeout, a double click on a form): one is added, and the retry gets it back, with its secret,
key or code for SHOWN_AGAIN_FOR; later, 409. Two copies at once add one too, also at the
limit."""

import asyncio
import threading
import uuid
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from sqlmodel import select, update

from app.core.db import sync_session
from app.core.security import SHOWN_AGAIN_FOR, decrypt
from app.models import ApiKey, Invite, Webhook
from app.services import api_keys, users, webhooks
from app.services.api_keys import shown_again_key
from tests.test_api_keys import _update_user
from tests.test_web import PASSWORD, _api_headers, csrf, signup
from tests.test_webhooks import HOOKS, receiver  # noqa: F401 (fixture)

KEYS = "/api/v1/api-keys"
HEALTH_KEYS = "/integrations/apple-health/keys"


def _added_long_ago(model: type[Webhook] | type[ApiKey] | type[Invite]) -> None:
    """Move every row's creation back past the window, as if the retry came late."""
    with sync_session() as s:
        s.exec(update(model).values(created_at=datetime.now(UTC) - SHOWN_AGAIN_FOR * 1.1))  # type: ignore[call-overload]
        s.commit()


def _count(model: type[Webhook] | type[ApiKey] | type[Invite]) -> int:
    with sync_session() as s:
        return len(s.exec(select(model)).all())


# --- Webhooks -----------------------------------------------------------------------------


async def test_a_webhook_sent_again_is_added_once(client, receiver):
    await signup(client)
    headers = await _api_headers(client)
    body = {"url": "https://hooks.example.com/in", "client_id": "hook-1"}
    first = await client.post(HOOKS, json=body, headers=headers)
    assert first.status_code == 201, first.text
    assert first.json()["client_id"] == "hook-1"
    # Whatever the rest of the request says, the retry gets the one added, with its secret.
    again = await client.post(
        HOOKS, json={**body, "url": "https://hooks.example.com/other"}, headers=headers
    )
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    # Without a client_id, each request adds one, as before.
    for _ in range(2):
        r = await client.post(HOOKS, json={"url": body["url"]}, headers=headers)
        assert r.status_code == 201
    assert len((await client.get(HOOKS, headers=headers)).json()) == 3

    # Later, it's still found (nothing is added), but its secret isn't shown again.
    _added_long_ago(Webhook)
    late = await client.post(HOOKS, json=body, headers=headers)
    assert late.status_code == 409 and "isn't shown again" in late.json()["detail"]
    assert first.json()["secret"] not in late.text
    assert len((await client.get(HOOKS, headers=headers)).json()) == 3


async def test_webhook_copies_at_once_add_one_even_at_the_cap(
    client,
    receiver,
    monkeypatch,
):
    """Copies sent together each look before any is stored: the one that adds it holds the
    user's row, and the others, waiting for it, find what it added (never a 400 at the cap)."""
    monkeypatch.setattr(webhooks, "MAX_PER_USER", 2)
    await signup(client)
    headers = await _api_headers(client)
    await client.post(HOOKS, json={"url": "https://hooks.example.com/0"}, headers=headers)
    body = {"url": "https://hooks.example.com/1", "client_id": "same"}
    # Every copy waits in the address check (after its first look, before the lock) until all
    # five are there, so none can find what another added until they meet at the lock.
    together = threading.Barrier(5, timeout=10)
    checked = webhooks.target

    def target(url: str) -> webhooks.Target:
        together.wait()
        return checked(url)

    monkeypatch.setattr(webhooks, "target", target)
    results = await asyncio.gather(
        *(client.post(HOOKS, json=body, headers=headers) for _ in range(5))
    )
    assert sorted(r.status_code for r in results) == [200, 200, 200, 200, 201]
    assert len({(r.json()["id"], r.json()["secret"]) for r in results}) == 1
    assert len((await client.get(HOOKS, headers=headers)).json()) == 2
    monkeypatch.setattr(webhooks, "target", checked)
    # At the cap, a retry still gets its answer.
    assert (await client.post(HOOKS, json=body, headers=headers)).status_code == 200
    r = await client.post(HOOKS, json={**body, "client_id": "new"}, headers=headers)
    assert r.status_code == 400


async def test_webhook_client_ids_are_each_users_own(client, receiver, app):
    await signup(client)
    body = {"url": "https://hooks.example.com/in", "client_id": "hook-1"}
    mine = await client.post(HOOKS, json=body, headers=await _api_headers(client))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        await signup(other, "other@example.com")
        r = await other.post(
            "/api/v1/auth/login",
            data={"username": "other@example.com", "password": "hunter2hunter2"},
        )
        theirs = await other.post(
            HOOKS, json=body, headers={"Authorization": f"Bearer {r.json()['access_token']}"}
        )
    assert (mine.status_code, theirs.status_code) == (201, 201)
    assert mine.json()["id"] != theirs.json()["id"]
    assert mine.json()["secret"] != theirs.json()["secret"]


async def test_the_webhook_form_sent_twice_adds_one(client, receiver):
    await signup(client)
    page = (await client.get("/settings")).text
    client_id = page.split('action="/settings/webhooks"')[1].split('name="client_id" value="')[1]
    client_id = client_id.split('"')[0]
    uuid.UUID(client_id)  # a fresh one each time the page is shown
    data = {"url": "https://hooks.example.com/in", "client_id": client_id, "csrf": csrf(client)}
    first = await client.post("/settings/webhooks", data=data)
    second = await client.post("/settings/webhooks", data=data)
    assert (first.status_code, second.status_code) == (200, 200)
    secret = first.text.split("whsec_")[1].split('"')[0]
    assert f"whsec_{secret}" in second.text
    assert _count(Webhook) == 1
    _added_long_ago(Webhook)
    late = await client.post("/settings/webhooks", data=data)
    assert late.status_code == 400 and "isn&#39;t shown again" in late.text
    assert "whsec_" not in late.text and _count(Webhook) == 1


# --- API keys -----------------------------------------------------------------------------


async def test_an_api_key_sent_again_is_made_once(client, auth_headers, queue):
    _update_user("runner@example.com", is_superuser=True)
    body = {"name": "prometheus", "scopes": ["metrics"], "client_id": "key-1"}
    first = await client.post(KEYS, json=body, headers=auth_headers)
    assert first.status_code == 201, first.text
    created = first.json()
    assert created["client_id"] == "key-1"
    again = await client.post(KEYS, json={**body, "name": "other"}, headers=auth_headers)
    assert again.status_code == 200 and again.json() == created
    assert _count(ApiKey) == 1

    # The copy for retries is kept encrypted, in Redis only, for the window.
    redis = queue.connection
    stored = redis.get(shown_again_key(uuid.UUID(created["id"])))
    assert created["key"].encode() not in stored and decrypt(stored.decode()) == created["key"]
    assert 0 < redis.ttl(shown_again_key(uuid.UUID(created["id"]))) <= SHOWN_AGAIN_FOR.seconds
    # A key made without a client_id keeps no copy.
    r = await client.post(KEYS, json={**body, "client_id": None}, headers=auth_headers)
    assert r.status_code == 201
    assert redis.get(shown_again_key(uuid.UUID(r.json()["id"]))) is None

    # Once the copy has expired, the key isn't shown again, and nothing new is made.
    redis.delete(shown_again_key(uuid.UUID(created["id"])))
    late = await client.post(KEYS, json=body, headers=auth_headers)
    assert late.status_code == 409 and created["key"] not in late.text
    assert _count(ApiKey) == 2


async def test_api_key_copies_at_once_make_one(client, auth_headers):
    _update_user("runner@example.com", is_superuser=True)
    body = {"name": "prometheus", "scopes": ["metrics"], "client_id": "same"}
    results = await asyncio.gather(
        *(client.post(KEYS, json=body, headers=auth_headers) for _ in range(5))
    )
    assert sorted(r.status_code for r in results) == [200, 200, 200, 200, 201]
    assert len({r.json()["key"] for r in results}) == 1
    assert _count(ApiKey) == 1


async def test_without_redis_a_key_is_still_made_and_a_retry_gets_409(
    client, auth_headers, queue, monkeypatch
):
    _update_user("runner@example.com", is_superuser=True)

    def down(*args, **kwargs):
        raise RedisError("down")

    monkeypatch.setattr(queue.connection, "set", down)
    monkeypatch.setattr(queue.connection, "get", down)
    body = {"name": "prometheus", "scopes": ["metrics"], "client_id": "key-1"}
    assert (await client.post(KEYS, json=body, headers=auth_headers)).status_code == 201
    assert (await client.post(KEYS, json=body, headers=auth_headers)).status_code == 409
    assert _count(ApiKey) == 1


def _health_key(html: str) -> str:
    return html.split('class="key" type="text" value="')[1].split('"')[0]


async def test_health_key_form_sent_twice_makes_one_even_at_the_cap(client, queue, monkeypatch):
    monkeypatch.setattr(api_keys, "OWN_MAX", 2)
    await signup(client)
    page = (await client.get("/integrations")).text
    assert f'action="{HEALTH_KEYS}"' in page and 'name="client_id" value="' in page
    data = {"name": "Shortcut", "csrf": csrf(client)}
    await client.post(HEALTH_KEYS, data=data)
    data["client_id"] = "same"
    results = await asyncio.gather(*(client.post(HEALTH_KEYS, data=data) for _ in range(4)))
    assert [r.status_code for r in results] == [200] * 4
    assert len({_health_key(r.text) for r in results}) == 1
    assert _count(ApiKey) == 2
    # At the cap, the form sent again still shows its key; another one is refused.
    assert (await client.post(HEALTH_KEYS, data=data)).status_code == 200
    r = await client.post(HEALTH_KEYS, data={**data, "client_id": "new"})
    assert r.status_code == 400 and "You have 2 keys" in r.text
    # Once its copy has expired, the form sent again says so, and shows no key.
    for key in queue.connection.keys(shown_again_key("*")):  # type: ignore[arg-type]
        queue.connection.delete(key)
    late = await client.post(HEALTH_KEYS, data=data)
    assert late.status_code == 400 and "isn&#39;t shown again" in late.text
    assert 'class="key"' not in late.text and _count(ApiKey) == 2


async def test_health_key_client_ids_are_each_users_own(client, app):
    await signup(client)
    data = {"name": "Shortcut", "client_id": "same", "csrf": csrf(client)}
    mine = _health_key((await client.post(HEALTH_KEYS, data=data)).text)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        await signup(other, "other@example.com")
        r = await other.post(HEALTH_KEYS, data={**data, "csrf": csrf(other)})
        theirs = _health_key(r.text)
    assert mine != theirs and _count(ApiKey) == 2


async def test_the_superusers_key_form_sent_twice_makes_one(client, queue):
    await signup(client)
    _update_user("runner@example.com", is_superuser=True)
    page = (await client.get("/settings")).text
    assert page.split('action="/settings/api-keys"')[1].count('name="client_id"') >= 1
    data = {"name": "grafana", "scopes": "metrics", "client_id": "same", "csrf": csrf(client)}
    first = await client.post("/settings/api-keys", data=data)
    second = await client.post("/settings/api-keys", data=data)
    assert (first.status_code, second.status_code) == (200, 200)
    with sync_session() as s:
        row = s.exec(select(ApiKey)).one()
    shown = f'value="tk_{row.prefix}_'
    assert shown in first.text and shown in second.text
    queue.connection.delete(shown_again_key(row.id))
    late = await client.post("/settings/api-keys", data=data)
    assert late.status_code == 400 and shown not in late.text and _count(ApiKey) == 1


@pytest.mark.parametrize("path", ["/settings", "/integrations", "/admin"])
async def test_each_page_gets_a_fresh_client_id(client, path):
    await signup(client)
    _update_user("runner@example.com", is_superuser=True)

    def ids(html: str) -> list[str]:
        return [part.split('"')[0] for part in html.split('name="client_id" value="')[1:]]

    first, second = ids((await client.get(path)).text), ids((await client.get(path)).text)
    assert first and not set(first) & set(second)


# --- Invites (the phone app's Settings > Invite someone, its 0.38.0) ------------------------

INVITES = "/api/v1/admin/invites"


async def test_an_invite_sent_again_is_made_once(client, auth_headers, queue):
    _update_user("runner@example.com", is_superuser=True)
    body = {"client_id": "B6F1C2D3-4E5F-4A6B-8C7D-9E0F1A2B3C4D"}  # the app's own id for it
    first = await client.post(INVITES, json=body, headers=auth_headers)
    assert first.status_code == 201, first.text
    created = first.json()
    assert created["client_id"] == body["client_id"] and created["code"].startswith("inv_")
    # Sent again, whatever else it says: the same invite and code, 200, and no second invite.
    again = await client.post(INVITES, json={**body, "note": "Ada"}, headers=auth_headers)
    assert again.status_code == 200 and again.json() == created
    assert _count(Invite) == 1
    # The code still works once: the retry gave back the code that was stored.
    with sync_session() as s:
        assert s.exec(select(Invite)).one().code_hash == users.hash_code(created["code"])

    # The copy for retries is kept encrypted, in Redis only, for the window.
    redis = queue.connection
    key = users.invite_shown_again_key(uuid.UUID(created["id"]))
    stored = redis.get(key)
    assert created["code"].encode() not in stored and decrypt(stored.decode()) == created["code"]
    assert 0 < redis.ttl(key) <= SHOWN_AGAIN_FOR.seconds
    # One made without a client_id keeps no copy (an empty body: the app's 0.38.0).
    r = await client.post(INVITES, json={}, headers=auth_headers)
    assert r.status_code == 201 and r.json()["client_id"] is None
    assert redis.get(users.invite_shown_again_key(uuid.UUID(r.json()["id"]))) is None

    # Once the copy has expired, the code isn't shown again, and nothing new is made.
    redis.delete(key)
    late = await client.post(INVITES, json=body, headers=auth_headers)
    assert late.status_code == 409 and created["code"] not in late.text
    assert "withdraw it" in late.json()["detail"]
    assert _count(Invite) == 2
    # Too long a client_id is refused, as everywhere.
    r = await client.post(INVITES, json={"client_id": "x" * 101}, headers=auth_headers)
    assert r.status_code == 422


async def test_invite_copies_at_once_make_one(client, auth_headers, monkeypatch):
    """Copies sent together each look before any is stored: the one that makes it holds the
    superuser's row, and the others, waiting for it, find what it made (never a 500 on the
    unique client_id)."""
    _update_user("runner@example.com", is_superuser=True)
    body = {"client_id": "same"}
    # Every copy waits while keeping its code (after its first look, before the lock) until all
    # five are there, so none can find what another made until they meet at the lock.
    together = threading.Barrier(5, timeout=10)
    keep = users._keep_code

    def keep_together(redis, invite_id, code) -> None:
        together.wait()
        keep(redis, invite_id, code)

    monkeypatch.setattr(users, "_keep_code", keep_together)
    results = await asyncio.gather(
        *(client.post(INVITES, json=body, headers=auth_headers) for _ in range(5))
    )
    assert sorted(r.status_code for r in results) == [200, 200, 200, 200, 201]
    assert len({r.json()["code"] for r in results}) == 1
    assert _count(Invite) == 1


async def test_without_redis_an_invite_is_still_made_and_a_retry_gets_409(
    client, auth_headers, queue, monkeypatch
):
    _update_user("runner@example.com", is_superuser=True)

    def down(*args, **kwargs):
        raise RedisError("down")

    monkeypatch.setattr(queue.connection, "set", down)
    monkeypatch.setattr(queue.connection, "get", down)
    body = {"client_id": "invite-1"}
    assert (await client.post(INVITES, json=body, headers=auth_headers)).status_code == 201
    assert (await client.post(INVITES, json=body, headers=auth_headers)).status_code == 409
    assert _count(Invite) == 1


async def test_invite_client_ids_are_each_superusers_own(client, auth_headers, app):
    _update_user("runner@example.com", is_superuser=True)
    body = {"client_id": "same"}
    mine = (await client.post(INVITES, json=body, headers=auth_headers)).json()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        await signup(other, "other@example.com")
        _update_user("other@example.com", is_superuser=True)
        login = {"username": "other@example.com", "password": PASSWORD}
        token = (await other.post("/api/v1/auth/login", data=login)).json()["access_token"]
        r = await other.post(INVITES, json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 201 and r.json()["code"] != mine["code"]
    assert _count(Invite) == 2


def _invite_code(html: str) -> str:
    return html.split('id="new-invite-code"')[0].rsplit('value="', 1)[1].split('"')[0]


async def test_the_invite_form_sent_twice_makes_one(client, queue):
    await signup(client)
    _update_user("runner@example.com", is_superuser=True)
    page = (await client.get("/admin")).text
    assert page.split('action="/admin/invites"')[1].split("</form>")[0].count('name="client_id"')
    data = {"note": "Ada", "client_id": "same", "csrf": csrf(client)}
    first = await client.post("/admin/invites", data=data)
    second = await client.post("/admin/invites", data=data)
    assert (first.status_code, second.status_code) == (200, 200)
    assert _invite_code(first.text) == _invite_code(second.text)
    assert _count(Invite) == 1
    with sync_session() as s:
        row = s.exec(select(Invite)).one()
    queue.connection.delete(users.invite_shown_again_key(row.id))
    late = await client.post("/admin/invites", data=data)
    assert late.status_code == 409 and "isn&#39;t shown again" in late.text
    assert 'id="new-invite-code"' not in late.text and _count(Invite) == 1
