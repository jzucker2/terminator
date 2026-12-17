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


def _after_the_check(monkeypatch, then) -> None:
    """Run `then()` in each request just after its current password was checked (and before
    the change), as if something else happened in between."""
    from app.services import rate_limit

    checked = rate_limit.password_again

    def password_again(*args, **kwargs):
        right = checked(*args, **kwargs)
        then()
        return right

    monkeypatch.setattr(rate_limit, "password_again", password_again)


async def test_of_two_changes_at_once_only_the_first_goes_through(client, monkeypatch):
    """Both pass the check before either changes it: under the lock, the second finds its login
    ended by the first (401: every password change ends the other logins), so the first's new
    tokens and password stand."""
    import asyncio
    import threading

    await signup(client)
    one, two = await _login(client), await _login(client)
    together = threading.Barrier(2, timeout=10)
    _after_the_check(monkeypatch, together.wait)
    results = await asyncio.gather(
        *(
            client.post(
                URL,
                json={"current_password": PASSWORD, "new_password": new},
                headers=_bearer(tokens),
            )
            for tokens, new in ((one, "first-new-1"), (two, "second-new-2"))
        )
    )
    assert sorted(r.status_code for r in results) == [200, 401]
    (won,) = [r for r in results if r.status_code == 200]
    assert await _works(client, won.json())
    winner = "first-new-1" if won is results[0] else "second-new-2"
    loser = "second-new-2" if winner == "first-new-1" else "first-new-1"
    assert await _login(client, winner) and not await _login(client, loser)


async def test_a_login_ended_meanwhile_changes_nothing(client, monkeypatch):
    """Logged out everywhere (or the phone removed) between the check and the change: 401, and
    the password stays as it was."""
    from sqlmodel import col, delete, update

    from app.models import User

    r = await client.post(f"{API}/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 201
    body = {"current_password": PASSWORD, "new_password": NEW}

    def log_out_everywhere() -> None:
        with sync_session() as s:
            s.exec(update(User).values(session_epoch=col(User.session_epoch) + 1))
            s.commit()

    def remove_devices() -> None:
        with sync_session() as s:
            s.exec(delete(Device))
            s.commit()

    for meanwhile in (log_out_everywhere, remove_devices):
        phone = await _log_in(client)
        with monkeypatch.context() as patched:
            _after_the_check(patched, meanwhile)
            r = await client.post(URL, json=body, headers=_bearer(phone))
        assert r.status_code == 401, meanwhile.__name__
        assert await _login(client) and not await _login(client, NEW)


async def test_the_change_and_ending_the_logins_are_one(client, monkeypatch):
    """If ending the other logins fails, the password isn't changed either: a stolen login
    never outlives the password it was made with."""
    import pytest

    from app.services import users

    await signup(client)
    tokens, other = await _login(client), await _login(client)

    async def fails(*args, **kwargs):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(users, "_end_logins", fails)
    with pytest.raises(RuntimeError):
        await client.post(
            URL, json={"current_password": PASSWORD, "new_password": NEW}, headers=_bearer(tokens)
        )
    assert await _login(client) and not await _login(client, NEW)
    assert await _works(client, other)


async def _until_it_waits_for_a_lock(task) -> None:
    """Return once Postgres shows a query of this database waiting for a lock (`task`'s);
    fail if `task` finishes first, never having waited."""
    import asyncio

    from sqlalchemy import text

    for _ in range(500):
        if task.done():
            raise AssertionError(f"it didn't wait: {task.result().status_code}")
        with sync_session() as s:
            waiting = s.exec(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ).one()[0]
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it never waited for a lock")


async def test_removing_the_phone_waits_for_the_change(client, monkeypatch):
    """Removing a device holds the user's row first, as a password change does: a removal sent
    during the change waits for it, then logs the phone out; it never slips in between the
    check and the change. (And the two lock in the same order, so they can't deadlock.)"""
    import asyncio

    from app.services import users

    r = await client.post(f"{API}/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 201
    phone = await _log_in(client)
    ipad = await _log_in(client, name="Ada's iPad", push_token=NEW_TOKEN, client_id=IPAD)
    end_logins = users._end_logins
    removal: list[asyncio.Task] = []

    async def remove_the_phone_meanwhile(*args, **kwargs):
        removal.append(
            asyncio.create_task(
                client.delete(f"{API}/devices/{phone['device_id']}", headers=_bearer(ipad))
            )
        )
        await _until_it_waits_for_a_lock(removal[0])
        return await end_logins(*args, **kwargs)

    monkeypatch.setattr(users, "_end_logins", remove_the_phone_meanwhile)
    r = await client.post(
        URL, json={"current_password": PASSWORD, "new_password": NEW}, headers=_bearer(phone)
    )
    assert r.status_code == 200, r.text
    # Then the removal goes ahead (the iPad's login had passed its check before the change),
    # and the phone is logged out after all.
    assert (await removal[0]).status_code == 204
    assert not await _works(client, r.json())


async def _lock_waits() -> int:
    from sqlalchemy import text

    with sync_session() as s:
        return s.exec(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ).one()[0]


async def test_a_phone_logging_in_during_the_change_doesnt_wait(client, monkeypatch):
    """A login that moves a push token locks that device, then adds its own, which takes a key
    share on the user's row. The change holds the user's row without blocking that (`FOR NO
    KEY UPDATE`), so the login finishes; with `FOR UPDATE` the two would deadlock (the change
    waiting to delete the device the login holds)."""
    import asyncio

    from app.services import users

    r = await client.post(f"{API}/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 201
    phone = await _log_in(client)
    await _log_in(client, name="Ada's iPad", push_token=NEW_TOKEN, client_id=IPAD)
    end_logins = users._end_logins
    logins: list[asyncio.Task] = []

    async def a_phone_logs_in_meanwhile(*args, **kwargs):
        another = "5D4C3B2A-1F0E-4D9C-8B7A-6F5E4D3C2B1A"
        task = asyncio.create_task(
            _log_in(client, name="Ada's new iPhone", push_token=NEW_TOKEN, client_id=another)
        )
        logins.append(task)
        for _ in range(500):
            assert not await _lock_waits(), "the login waits for the change's lock"
            if task.done():
                break
            await asyncio.sleep(0.01)
        assert task.done() and task.result()["device_id"]
        return await end_logins(*args, **kwargs)

    monkeypatch.setattr(users, "_end_logins", a_phone_logs_in_meanwhile)
    r = await client.post(
        URL, json={"current_password": PASSWORD, "new_password": NEW}, headers=_bearer(phone)
    )
    assert r.status_code == 200, r.text
    # The new phone logged in before the change ended every other login: it's logged out.
    assert await _works(client, r.json()) and not await _works(client, logins[0].result())
