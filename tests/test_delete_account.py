"""Deleting an account: Settings, DELETE /users/me and the delete-user command. Everything of
the user's goes, after revoking our access at Strava; if Strava can't be reached, nothing does."""

from datetime import UTC, datetime

import pytest
from sqlmodel import select
from stravalib import exc

from app.cli import CliError, delete_user, main
from app.core.db import sync_session
from app.models import ApiKey, Device, StravaAccount, StravaActivity, StravaGear, User, Webhook
from app.models.api_key import ApiKeyScope
from app.models.device import DevicePlatform
from app.services import strava
from app.services.api_keys import new_api_key
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_web import PASSWORD, csrf, link_strava, make_superuser, other_client, signup

API = "/api/v1"
EMAIL = "runner@example.com"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(activities=[make_activity(1, gear_id="g1"), make_activity(2, days_ago=2)])
    f.gear = {"g1": make_gear("g1")}
    monkeypatch.setattr(strava, "new_client", f)
    return f


def _counts() -> dict[str, int]:
    """Rows of everything a user can have."""
    tables = {
        "users": User,
        "strava_accounts": StravaAccount,
        "activities": StravaActivity,
        "gear": StravaGear,
        "devices": Device,
        "webhooks": Webhook,
        "api_keys": ApiKey,
    }
    with sync_session() as s:
        return {name: len(s.exec(select(table)).all()) for name, table in tables.items()}


EMPTY = dict.fromkeys(
    ("users", "strava_accounts", "activities", "gear", "devices", "webhooks", "api_keys"), 0
)


async def _user_with_everything(client) -> None:
    """A signed-up, Strava-linked user with a device, a webhook and an API key (a metrics
    key, so they're a superuser: the only scope there is)."""
    await signup(client)
    await link_strava(client)
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == EMAIL)).one()
        user.is_superuser = True
        s.add(
            Device(
                user_id=user.id,
                name="Phone",
                platform=DevicePlatform.ios,
                last_seen_at=datetime.now(UTC),
            )
        )
        s.add(Webhook(user_id=user.id, url="https://hooks.example.com/x", secret_enc="x"))
        key, _ = new_api_key(user, "prometheus", [ApiKeyScope.metrics])
        s.add(key)
        s.commit()
    assert _counts() == {
        "users": 1,
        "strava_accounts": 1,
        "activities": 2,
        "gear": 1,
        "devices": 1,
        "webhooks": 1,
        "api_keys": 1,
    }


async def _delete(client, password: str = PASSWORD):
    return await client.post(
        "/settings/delete-account", data={"password": password, "csrf": csrf(client)}
    )


async def test_settings_deletes_everything(client, fake):
    await _user_with_everything(client)
    r = await _delete(client)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?msg=account_deleted"
    assert ("deauthorize", "access-1") in fake.calls  # revoked at Strava first
    assert _counts() == EMPTY
    assert (await client.get("/settings")).status_code == 303  # logged out
    page = (await client.get("/login?msg=account_deleted")).text
    assert "Your account and all its data are deleted." in page
    await signup(client)  # the address is free again


async def test_a_wrong_password_deletes_nothing(client, fake):
    await _user_with_everything(client)
    before = _counts()
    r = await _delete(client, "not-my-password")
    assert r.status_code == 400
    assert "The password is wrong." in r.text
    assert _counts() == before
    assert not any(call[0] == "deauthorize" for call in fake.calls)


async def test_strava_unreachable_deletes_nothing(client, fake):
    await _user_with_everything(client)
    before = _counts()
    fake.deauthorize_error = exc.Fault("503 Service Unavailable")
    r = await _delete(client)
    assert r.headers["location"] == "/settings?msg=delete_failed#delete-account"
    assert _counts() == before
    assert (await client.get("/settings")).status_code == 200  # still logged in


async def test_a_revoked_grant_does_not_stop_it(client, fake):
    await _user_with_everything(client)
    fake.deauthorize_error = exc.AccessUnauthorized("Unauthorized")  # already gone at Strava
    assert (await _delete(client)).headers["location"] == "/login?msg=account_deleted"
    assert _counts() == EMPTY


async def test_without_strava(client, fake):
    await signup(client)
    assert (await _delete(client)).headers["location"] == "/login?msg=account_deleted"
    assert _counts() == EMPTY
    assert fake.calls == []


async def test_only_that_user_is_deleted(client, fake, app):
    await _user_with_everything(client)
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        await _delete(other)
    assert _counts()["users"] == 1
    assert _counts()["activities"] == 2


async def test_api_deletes_everything(client, fake):
    await _user_with_everything(client)
    r = await client.post(f"{API}/auth/login", data={"username": EMAIL, "password": PASSWORD})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.request("DELETE", f"{API}/users/me", headers=headers, json={"password": "x"})
    assert r.status_code == 403
    assert _counts()["users"] == 1

    fake.deauthorize_error = exc.Fault("503 Service Unavailable")
    r = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": PASSWORD}
    )
    assert r.status_code == 502
    assert _counts()["activities"] == 2

    fake.deauthorize_error = None
    r = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": PASSWORD}
    )
    assert r.status_code == 204
    assert _counts() == EMPTY
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401


async def test_superusers_are_told_what_more_goes(client, fake, app):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'id="delete-account"' in page and "You're a superuser" not in page

    make_superuser()
    page = (await client.get("/settings")).text
    assert "You're a superuser" in page
    assert "You're also the only superuser" in page

    async with await other_client(app) as other:
        await signup(other, "other@example.com")
    make_superuser("other@example.com")
    page = (await client.get("/settings")).text
    assert "You're a superuser" in page
    assert "only superuser" not in page


async def test_cli_delete_user(client, fake, capsys):
    await _user_with_everything(client)
    with sync_session() as s:
        with pytest.raises(CliError, match="no user"):
            delete_user(s, "nobody@example.com", confirmed=True)
        with pytest.raises(CliError, match="add --yes"):
            delete_user(s, EMAIL, confirmed=False)
        fake.deauthorize_error = exc.Fault("503 Service Unavailable")
        with pytest.raises(CliError, match="nothing was deleted"):
            delete_user(s, EMAIL, confirmed=True)
    assert _counts()["activities"] == 2

    fake.deauthorize_error = None
    capsys.readouterr()  # drop the logs so far
    main(["delete-user", "Runner@Example.com", "--yes"])
    printed = capsys.readouterr().out.splitlines()
    assert printed[-1] == f"deleted {EMAIL} and all their data"
    assert _counts() == EMPTY
