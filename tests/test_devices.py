"""Phone app devices: logins tied to a device, push tokens, and removing devices."""

import asyncio

from sqlmodel import select

from app.core.db import sync_session
from app.models import Device
from tests.test_admin import _register
from tests.test_web import csrf, signup

API = "/api/v1"
PASSWORD = "hunter2hunter2"


async def _device_login(client, email="a@example.com", **device):
    body = {
        "email": email,
        "password": PASSWORD,
        "device": {"name": "Ada's iPhone", "platform": "ios", "app_version": "1.0", **device},
    }
    return await client.post(f"{API}/auth/device-login", json=body)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_device_login_ties_tokens_to_a_device(client):
    await _register(client, "a@example.com")
    r = await _device_login(client, push_token="apns-1")
    assert r.status_code == 201, r.text
    body = r.json()
    headers = _bearer(body["access_token"])
    devices = (await client.get(f"{API}/devices", headers=headers)).json()
    assert len(devices) == 1
    d = devices[0]
    assert (d["id"], d["name"], d["platform"], d["app_version"]) == (
        body["device_id"],
        "Ada's iPhone",
        "ios",
        "1.0",
    )
    assert d["has_push_token"] is True and d["current"] is True and "push_token" not in d

    # Removing the device logs it out: access and refresh tokens both stop working.
    r = await client.delete(f"{API}/devices/current", headers=headers)
    assert r.status_code == 204
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert r.status_code == 401


async def test_refresh_keeps_the_device(client):
    await _register(client, "a@example.com")
    body = (await _device_login(client)).json()
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert r.status_code == 200
    headers = _bearer(r.json()["access_token"])
    assert (await client.get(f"{API}/devices", headers=headers)).json()[0]["current"] is True


async def test_device_login_is_rate_limited_like_login(client, monkeypatch):
    from tests.test_admin import _set

    _set(monkeypatch, login_max_failures_per_email=2)
    await _register(client, "a@example.com")
    for _ in range(2):
        r = await client.post(
            f"{API}/auth/device-login",
            json={
                "email": "a@example.com",
                "password": "wrong-password",
                "device": {"name": "x", "platform": "ios"},
            },
        )
        assert r.status_code == 401
    assert (await _device_login(client)).status_code == 429


async def test_setting_the_push_token_later_and_moving_it(client):
    await _register(client, "a@example.com")
    await _register(client, "b@example.com")
    a = (await _device_login(client)).json()
    r = await client.patch(
        f"{API}/devices/current",
        headers=_bearer(a["access_token"]),
        json={"push_token": "apns-1", "push_sandbox": True, "app_version": "1.1"},
    )
    assert r.status_code == 200
    assert (r.json()["has_push_token"], r.json()["push_sandbox"], r.json()["app_version"]) == (
        True,
        True,
        "1.1",
    )
    # The same phone, now logged in as someone else: the token moves to their device.
    await _device_login(client, "b@example.com", push_token="apns-1")
    with sync_session() as s:
        tokens = {d.name + d.user_id.hex: d.push_token for d in s.exec(select(Device))}
    assert sorted(tokens.values(), key=str) == [None, "apns-1"]
    r = await client.get(f"{API}/devices", headers=_bearer(a["access_token"]))
    assert r.json()[0]["has_push_token"] is False

    r = await client.patch(
        f"{API}/devices/current", headers=_bearer(a["access_token"]), json={"push_token": None}
    )
    assert r.json()["has_push_token"] is False


async def test_ordinary_logins_are_not_devices(client):
    await _register(client, "a@example.com")
    r = await client.post(
        f"{API}/auth/login", data={"username": "a@example.com", "password": PASSWORD}
    )
    headers = _bearer(r.json()["access_token"])
    assert (await client.get(f"{API}/devices", headers=headers)).json() == []
    r = await client.patch(f"{API}/devices/current", headers=headers, json={"name": "x"})
    assert r.status_code == 409


async def test_removing_a_device_from_another_login(client):
    await _register(client, "a@example.com")
    await _register(client, "b@example.com")
    phone = (await _device_login(client)).json()
    r = await client.post(
        f"{API}/auth/login", data={"username": "a@example.com", "password": PASSWORD}
    )
    laptop = _bearer(r.json()["access_token"])
    other = (await _device_login(client, "b@example.com")).json()

    r = await client.delete(f"{API}/devices/{other['device_id']}", headers=laptop)
    assert r.status_code == 404  # someone else's
    r = await client.delete(f"{API}/devices/{phone['device_id']}", headers=laptop)
    assert r.status_code == 204
    r = await client.get(f"{API}/users/me", headers=_bearer(phone["access_token"]))
    assert r.status_code == 401
    r = await client.get(f"{API}/users/me", headers=_bearer(other["access_token"]))
    assert r.status_code == 200


async def test_log_out_everywhere_removes_devices(client):
    await _register(client, "a@example.com")
    phone = (await _device_login(client, push_token="apns-1")).json()
    headers = _bearer(phone["access_token"])
    assert (await client.post(f"{API}/auth/logout-all", headers=headers)).status_code == 204
    with sync_session() as s:
        assert s.exec(select(Device)).all() == []


async def test_settings_lists_and_removes_devices(client):
    await signup(client)
    assert "<h3>Devices</h3>" not in (await client.get("/settings")).text
    phone = (await _device_login(client, "runner@example.com", push_token="apns-1")).json()
    page = (await client.get("/settings")).text
    assert "Ada&#39;s iPhone" in page and "iOS 1.0" in page
    assert 'data-confirm="Remove “Ada&#39;s iPhone”?"' in page
    r = await client.post(
        f"/settings/devices/{phone['device_id']}/delete", data={"csrf": csrf(client)}
    )
    assert r.headers["location"] == "/settings?msg=device_removed#sessions"
    r = await client.get(f"{API}/users/me", headers=_bearer(phone["access_token"]))
    assert r.status_code == 401


async def test_two_logins_claiming_one_push_token_at_once(client):
    await _register(client, "a@example.com")
    await _register(client, "b@example.com")
    results = await asyncio.gather(
        *(
            _device_login(client, email, push_token="apns-shared")
            for email in ("a@example.com", "b@example.com") * 3
        )
    )
    assert [r.status_code for r in results] == [201] * 6
    with sync_session() as s:
        holders = s.exec(select(Device).where(Device.push_token == "apns-shared")).all()
    assert len(holders) == 1
