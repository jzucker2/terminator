"""Changing the password over the API (`POST /users/me/password`): the current one checked
again, every other login ended, and new tokens for this one; a phone keeps its device."""

import uuid

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import Device
from tests.test_mobile_app import (
    API,
    EMAIL,
    IPAD,
    NEW_TOKEN,
    PASSWORD,
    _bearer,
    _log_in,
)
from tests.test_web import csrf, signup

URL = f"{API}/users/me/password"
NEW = "new-password-1"


async def _login(client, password: str = PASSWORD) -> dict:
    r = await client.post(f"{API}/auth/login", data={"username": EMAIL, "password": password})
    return r.json() if r.status_code == 200 else {}


async def _works(client, tokens: dict) -> bool:
    me = await client.get(f"{API}/users/me", headers=_bearer(tokens))
    refreshed = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert (me.status_code == 200) == (refreshed.status_code == 200)
    return me.status_code == 200


async def test_changing_the_password_ends_every_other_login(client):
    await signup(client)  # the browser's session too
    tokens, other = await _login(client), await _login(client)
    body = {"current_password": PASSWORD, "new_password": NEW}

    # The current one is checked; the new one is 8 to 128 characters.
    r = await client.post(URL, json={**body, "current_password": "wrong"}, headers=_bearer(tokens))
    assert r.status_code == 403 and r.json()["detail"] == "Wrong password"
    for short_or_long in ("short", "x" * 129):
        r = await client.post(
            URL, json={**body, "new_password": short_or_long}, headers=_bearer(tokens)
        )
        assert r.status_code == 422
    assert await _works(client, tokens) and await _works(client, other)  # nothing changed

    r = await client.post(URL, json=body, headers=_bearer(tokens))
    assert r.status_code == 200, r.text
    new = r.json()
    assert set(new) >= {"access_token", "refresh_token", "token_type"}
    # New tokens for this login; the old ones, another login's and the browser's end.
    assert await _works(client, new)
    assert not await _works(client, tokens) and not await _works(client, other)
    assert (await client.get("/settings")).status_code in (302, 303, 307)
    # The new password logs in; the old one doesn't.
    assert await _login(client, NEW) and not await _login(client)


async def test_a_phone_that_changes_it_keeps_its_device(client):
    r = await client.post(f"{API}/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 201
    phone = await _log_in(client)
    ipad = await _log_in(client, name="Ada's iPad", push_token=NEW_TOKEN, client_id=IPAD)

    body = {"current_password": PASSWORD, "new_password": NEW}
    r = await client.post(URL, json=body, headers=_bearer(phone))
    assert r.status_code == 200, r.text
    new = r.json()
    # The phone stays logged in, as the same device (its push token kept); the iPad is
    # logged out and its device removed, as on log out everywhere.
    assert await _works(client, new) and not await _works(client, phone)
    assert not await _works(client, ipad)
    devices = (await client.get(f"{API}/devices", headers=_bearer(new))).json()
    assert [(d["id"], d["current"]) for d in devices] == [(phone["device_id"], True)]
    with sync_session() as s:
        kept = s.get(Device, uuid.UUID(phone["device_id"]))
        assert kept is not None and kept.push_token is not None


async def test_wrong_ones_count_against_the_login_limits(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "login_max_failures_per_email", 2)
    await signup(client)
    headers = _bearer(await _login(client))
    for _ in range(2):
        r = await client.post(
            URL, json={"current_password": "wrong", "new_password": NEW}, headers=headers
        )
        assert r.status_code == 403
    # The limit is used up: even the right password waits now, here and on the web.
    r = await client.post(
        URL, json={"current_password": PASSWORD, "new_password": NEW}, headers=headers
    )
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    data = {"current": PASSWORD, "new": NEW, "confirm": NEW, "csrf": csrf(client)}
    assert (await client.post("/settings/password", data=data)).status_code == 429
    assert not await _login(client, NEW)
