"""Adding a webhook or an API key holds the user's row (so adds at the same moment can't pass the
cap or add one twice) the way `locks.hold_user` does, never `FOR UPDATE`, which a phone logging
in (adding its device, a key share on the user's row) would wait for."""

import asyncio

import httpx
from sqlmodel import select

from app.core.db import sync_session
from app.models import User
from app.services import api_keys, webhooks
from tests.test_mobile_app import API, EMAIL, IPAD, NEW_TOKEN, PASSWORD, _bearer, _log_in
from tests.test_password_change import _lock_waits

ANOTHER = "5D4C3B2A-1F0E-4D9C-8B7A-6F5E4D3C2B1A"


async def _phone_logs_in_meanwhile(client) -> None:
    """A phone logs in, moving a push token another device holds, while the caller holds the
    user's row: it must finish without waiting for that lock."""
    task = asyncio.create_task(
        _log_in(client, name="Ada's new iPhone", push_token=NEW_TOKEN, client_id=ANOTHER)
    )
    for _ in range(500):
        assert not await _lock_waits(), "the login waits for the user's row"
        if task.done():
            break
        await asyncio.sleep(0.01)
    assert task.done() and task.result()["device_id"]


async def _signed_up(client) -> dict:
    r = await client.post(f"{API}/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 201
    phone = await _log_in(client)
    await _log_in(client, name="Ada's iPad", push_token=NEW_TOKEN, client_id=IPAD)
    return phone


def _during_the_lock(monkeypatch, module, client) -> list[bool]:
    """Run the login when the service looks for the `client_id` again, after taking the lock."""
    by_client_id = module._by_client_id
    calls: list[bool] = []

    async def looking_again(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            await _phone_logs_in_meanwhile(client)
        return await by_client_id(*args, **kwargs)

    monkeypatch.setattr(module, "_by_client_id", looking_again)
    return calls


async def test_adding_a_webhook_doesnt_hold_up_a_phone_logging_in(client, monkeypatch):
    phone = await _signed_up(client)
    checked = webhooks.Target(httpx.URL("https://hooks.example.com/in"), ["192.0.2.10"])
    monkeypatch.setattr(webhooks, "target", lambda url: checked)
    calls = _during_the_lock(monkeypatch, webhooks, client)
    r = await client.post(
        f"{API}/webhooks",
        json={"url": "https://hooks.example.com/in", "client_id": "hook-1"},
        headers=_bearer(phone),
    )
    assert r.status_code == 201, r.text
    assert len(calls) == 2


async def test_making_an_api_key_doesnt_hold_up_a_phone_logging_in(client, monkeypatch):
    phone = await _signed_up(client)
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == EMAIL)).one()
        user.is_superuser = True
        s.add(user)
        s.commit()
    calls = _during_the_lock(monkeypatch, api_keys, client)
    r = await client.post(
        f"{API}/api-keys",
        json={"name": "metrics", "scopes": ["metrics"], "client_id": "key-1"},
        headers=_bearer(phone),
    )
    assert r.status_code == 201, r.text
    assert len(calls) == 2
