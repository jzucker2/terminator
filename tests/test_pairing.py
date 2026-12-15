"""Logging the phone app in with a QR code (services/pairing.py): Settings shows one after the
password again, and POST /auth/device-pair turns its code into device tokens, once, in time,
while the user's logins are those of then."""

import asyncio
import re
import time
from urllib.parse import parse_qs, urlparse

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import Device
from app.services import pairing
from tests.test_web import PASSWORD, csrf, signup

API = "/api/v1"
DEVICE = {"name": "Ada's iPhone", "platform": "ios", "app_version": "1.0"}


async def _show_qr(client, password: str = PASSWORD):
    return await client.post(
        "/settings/devices/pair", data={"password": password, "csrf": csrf(client)}
    )


async def _code(client) -> str:
    r = await _show_qr(client)
    assert r.status_code == 200, r.text
    found = re.search(r'<p class="pairing-code"><code>([0-9A-Z-]+)</code>', r.text)
    assert found
    return found.group(1)


async def _pair(client, code: str):
    return await client.post(f"{API}/auth/device-pair", json={"code": code, "device": DEVICE})


async def test_settings_shows_a_qr_code_that_logs_the_phone_in(client):
    await signup(client)
    r = await _show_qr(client)
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "no-store"  # shown once
    assert re.search(r'<svg [^>]*class="qr"', r.text) and "<title>QR code: scan it" in r.text
    assert "works <strong>once</strong>, for <strong>5 minutes</strong>" in r.text
    code = re.search(r'<p class="pairing-code"><code>([0-9A-Z-]+)</code>', r.text).group(1)
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){2}", code)

    r = await _pair(client, code.lower().replace("-", " "))  # as typed: case, spaces
    assert r.status_code == 201, r.text
    body = r.json()
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    devices = (await client.get(f"{API}/devices", headers=headers)).json()
    assert [(d["id"], d["name"], d["current"]) for d in devices] == [
        (body["device_id"], "Ada's iPhone", True)
    ]
    assert (await client.get(f"{API}/users/me", headers=headers)).json()["email"] == (
        "runner@example.com"
    )
    # Once only.
    assert (await _pair(client, code)).status_code == 401


def test_the_link_is_the_apps_contract():
    """terminator://pair?v=1&server=...&code=... (docs: accounts.md)."""
    link = pairing.pair_link("https://terminator.example.com/", "K7Q2-M9XD-4TPA")
    parsed = urlparse(link)
    assert (parsed.scheme, parsed.netloc) == ("terminator", "pair")
    assert parse_qs(parsed.query) == {
        "v": ["1"],
        "server": ["https://terminator.example.com"],
        "code": ["K7Q2-M9XD-4TPA"],
    }


async def test_the_qr_code_holds_the_link(client):
    """The QR's link names the address the page was reached at, and the code shown."""
    await signup(client)
    r = await _show_qr(client)
    code = re.search(r'<p class="pairing-code"><code>([0-9A-Z-]+)</code>', r.text).group(1)
    made = pairing.pair_link("http://test", code)
    assert pairing.qr_svg(made) in r.text  # the same QR code, for the same link


async def test_a_wrong_password_shows_no_qr_code(client):
    await signup(client)
    r = await _show_qr(client, "not-my-password")
    assert r.status_code == 400 and "The password is wrong." in r.text
    assert not re.search(r'<svg [^>]*class="qr"', r.text)


async def test_wrong_passwords_count_against_the_login_limits(client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "login_max_failures_per_email", 2)
    await signup(client)
    for _ in range(2):
        assert (await _show_qr(client, "nope-nope-nope")).status_code == 400
    r = await _show_qr(client)  # the right one, too late
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert not re.search(r'<svg [^>]*class="qr"', r.text)


@pytest.mark.parametrize("code", ["", "K7Q2-M9XD", "K7Q2-M9XD-4TPA", "K7Q2-M9XD-4TPA-XXXX"])
async def test_unknown_codes_are_refused(client, code):
    r = await _pair(client, code)
    assert r.status_code == 401
    assert "show a new one on Settings" in r.json()["detail"]


async def test_a_new_code_replaces_the_last(client):
    await signup(client)
    first = await _code(client)
    second = await _code(client)
    assert (await _pair(client, first)).status_code == 401
    assert (await _pair(client, second)).status_code == 201


async def test_an_expired_code_is_refused(client, queue):
    await signup(client)
    code = await _code(client)
    redis = queue.connection
    keys = redis.keys(pairing.PREFIX + "*")
    assert keys and all(0 < redis.ttl(k) <= pairing.TTL_S for k in keys)
    for key in keys:
        redis.delete(key)  # what its time running out does
    assert (await _pair(client, code)).status_code == 401


async def test_logging_out_everywhere_ends_an_unused_code(client):
    await signup(client)
    code = await _code(client)
    await client.post("/settings/logout-all", data={"csrf": csrf(client)})
    assert (await _pair(client, code)).status_code == 401


async def test_only_its_hash_is_kept(client, queue):
    await signup(client)
    code = await _code(client)
    redis = queue.connection
    stored = b" ".join(k + b" " + (redis.get(k) or b"") for k in redis.keys(pairing.PREFIX + "*"))
    assert pairing.normalize(code).encode() not in stored and code.encode() not in stored


async def test_an_inactive_user_cant_pair(client):
    from sqlmodel import select

    from app.core.db import sync_session
    from app.models import User

    await signup(client)
    code = await _code(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.is_active = False
        s.add(user)
        s.commit()
    assert (await _pair(client, code)).status_code == 403


async def test_wrong_codes_from_an_address_are_limited(client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "login_max_failures_per_ip", 3)
    for _ in range(3):
        assert (await _pair(client, "AAAA-AAAA-AAAA")).status_code == 401
    r = await _pair(client, "AAAA-AAAA-AAAA")
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_only_the_newest_code_works_even_when_two_are_made_at_once(queue):
    """Two codes made at the same moment (Bugbot on #47): the first one's create didn't delete
    it, so it's still stored, but it's no longer its user's newest, and redeem refuses it."""
    import uuid

    redis = queue.connection
    user = uuid.uuid4()
    first = pairing.create(redis, user, 0, "https://terminator.example.com")
    stored = redis.get(pairing._key(first.code))
    second = pairing.create(redis, user, 0, "https://terminator.example.com")
    assert redis.get(pairing._key(first.code)) is None  # the usual case: replaced, deleted
    redis.set(pairing._key(first.code), stored, ex=pairing.TTL_S)  # as if made at once
    assert pairing.redeem(redis, first.code) is None
    claim = pairing.redeem(redis, second.code)
    assert claim is not None and claim.user_id == user
    assert pairing.redeem(redis, second.code) is None  # and once only


# --- A login retried after a lost answer ------------------------------------------------------

INSTALL = "0F8E3B2A-1C4D-4E5F-9A6B-7C8D9E0F1A2B"


async def _pair_from(client, code: str, client_id: str | None = INSTALL):
    device = {**DEVICE, "client_id": client_id} if client_id else DEVICE
    return await client.post(f"{API}/auth/device-pair", json={"code": code, "device": device})


async def test_the_phone_that_used_a_code_can_send_it_again(client, queue):
    """The answer to a pairing can be lost after the server used the code: the same phone (its
    `client_id`) sends it again and gets the same device, logged in; no one else can."""
    await signup(client)
    code = await _code(client)
    first = await _pair_from(client, code)
    assert first.status_code == 201, first.text
    again = await _pair_from(client, code)
    assert again.status_code == 201, again.text
    assert again.json()["device_id"] == first.json()["device_id"]
    headers = {"Authorization": f"Bearer {again.json()['access_token']}"}
    assert len((await client.get(f"{API}/devices", headers=headers)).json()) == 1

    # Another phone, or one without a client id: a used code, 401.
    assert (await _pair_from(client, code, "another-install")).status_code == 401
    assert (await _pair_from(client, code, None)).status_code == 401
    # For RETRY_S, then not at all; only hashes kept.
    redis = queue.connection
    (used,) = redis.keys(pairing.PREFIX + "used:*")
    assert 0 < redis.ttl(used) <= pairing.RETRY_S
    stored = redis.get(used) or b""
    assert INSTALL.encode() not in stored and pairing.normalize(code).encode() not in used
    redis.delete(used)  # what its time running out does
    assert (await _pair_from(client, code)).status_code == 401


async def test_a_code_used_without_a_client_id_works_once(client, queue):
    await signup(client)
    code = await _code(client)
    assert (await _pair_from(client, code, None)).status_code == 201
    assert (await _pair_from(client, code)).status_code == 401
    assert queue.connection.keys(pairing.PREFIX + "used:*") == []


async def test_logging_out_everywhere_ends_a_retry(client):
    await signup(client)
    code = await _code(client)
    assert (await _pair_from(client, code)).status_code == 201
    await client.post("/settings/logout-all", data={"csrf": csrf(client)})
    assert (await _pair_from(client, code)).status_code == 401


async def test_a_removed_device_isnt_made_again_by_a_retry(client):
    """Bugbot on #63: removing the paired phone (from Settings: lost, or not mine) left the
    retry open, which made the device again with new tokens. A retry only gets back the device
    the code made, while it exists."""
    await signup(client)
    code = await _code(client)
    first = (await _pair_from(client, code)).json()
    headers = {"Authorization": f"Bearer {first['access_token']}"}
    r = await client.delete(f"{API}/devices/{first['device_id']}", headers=headers)
    assert r.status_code == 204
    assert (await _pair_from(client, code)).status_code == 401


async def test_two_copies_of_a_pairing_at_once_get_one_device(client, monkeypatch):
    """Bugbot on #63: a retry is what a slow first use brings, so it can arrive while the first
    is still storing its device. It waits for it (a lock on the install's id, taken before the
    code is used) and gets that device: both answers, one device. The first is held just after
    using the code, so the second comes in then."""
    await signup(client)
    code = await _code(client)
    real = pairing.redeem

    def slow_first(*args, **kwargs):
        claim = real(*args, **kwargs)
        if claim is not None and not claim.retry:
            time.sleep(0.5)  # in the threadpool: the other request runs meanwhile
        return claim

    monkeypatch.setattr(pairing, "redeem", slow_first)
    first, second = await asyncio.gather(_pair_from(client, code), _pair_from(client, code))
    assert (first.status_code, second.status_code) == (201, 201), (first.text, second.text)
    assert first.json()["device_id"] == second.json()["device_id"]
    headers = {"Authorization": f"Bearer {second.json()['access_token']}"}
    assert len((await client.get(f"{API}/devices", headers=headers)).json()) == 1


async def test_a_retry_never_makes_a_device(client, queue):
    """Bugbot on #63: a retry only gets back the device the first use made. If that use failed
    before storing one (here: the code used up, nothing else), the retry is refused, so no
    retry can make a device that removing would then not end."""
    await signup(client)
    code = await _code(client)
    assert pairing.redeem(queue.connection, code, INSTALL) is not None
    assert (await _pair_from(client, code)).status_code == 401
    with sync_session() as s:
        assert s.exec(select(Device)).all() == []
