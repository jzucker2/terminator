"""API keys: created by superusers, stored hashed, accepted only where their scope is."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from app.cli import CliError, create_api_key, list_api_keys, main, revoke_api_key
from app.core.config import Settings
from app.core.db import sync_session
from app.models import ApiKey, User
from app.models.api_key import ApiKeyScope
from app.services.api_keys import (
    ApiKeyError,
    authenticate,
    hash_key,
    new_api_key,
    split_key,
)

KEYS = "/api/v1/api-keys"


def _user(email: str, *, superuser: bool = False, active: bool = True) -> User:
    user = User(email=email, hashed_password="x", is_superuser=superuser, is_active=active)
    with sync_session() as s:
        s.add(user)
        s.commit()
        s.refresh(user)
        return user


def make_key(email: str = "prom-owner@example.com", **kwargs) -> str:
    """A metrics key owned by a new superuser. Used by the metrics tests too."""
    _user(email, superuser=True)
    with sync_session() as s:
        return create_api_key(s, email, "prometheus", [ApiKeyScope.metrics], kwargs.get("days"))


def _row(key: str) -> ApiKey:
    with sync_session() as s:
        return s.exec(select(ApiKey).where(ApiKey.prefix == split_key(key))).one()


def _update_row(key: str, **values) -> None:
    with sync_session() as s:
        row = s.exec(select(ApiKey).where(ApiKey.prefix == split_key(key))).one()
        for k, v in values.items():
            setattr(row, k, v)
        s.add(row)
        s.commit()


def _update_user(email: str, **values) -> None:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        for k, v in values.items():
            setattr(user, k, v)
        s.add(user)
        s.commit()


@pytest.fixture
def metrics_app(_migrated_db) -> FastAPI:
    from app.main import create_app

    return create_app(Settings(metrics_enabled=True))  # type: ignore[call-arg]


@pytest.fixture
async def mclient(metrics_app):
    async with AsyncClient(transport=ASGITransport(app=metrics_app), base_url="http://t") as c:
        yield c


async def _scrape(client: AsyncClient, key: str | None) -> int:
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
    return (await client.get("/metrics", headers=headers)).status_code


# --- Keys themselves ------------------------------------------------------------------


def test_key_format_and_only_the_hash_is_stored(_migrated_db):
    key = make_key()
    assert key.startswith("tk_")
    prefix = split_key(key)
    assert prefix is not None and len(prefix) == 12
    row = _row(key)
    assert row.key_hash == hash_key(key) and key not in row.key_hash
    assert row.scopes == ["metrics"]
    assert row.expires_at is None and row.last_used_at is None


@pytest.mark.parametrize("bad", ["", "tk_", "tk__x", "tk_abc_", "xx_abc_def", "not-a-key"])
def test_malformed_keys_have_no_prefix(bad):
    assert split_key(bad) is None


def test_only_superusers_can_own_metrics_keys(_migrated_db):
    regular = _user("regular@example.com")
    with pytest.raises(ApiKeyError, match="only a superuser"):
        new_api_key(regular, "prometheus", [ApiKeyScope.metrics])
    inactive = _user("gone@example.com", superuser=True, active=False)
    with pytest.raises(ApiKeyError, match="inactive"):
        new_api_key(inactive, "prometheus", [ApiKeyScope.metrics])
    with pytest.raises(ApiKeyError, match="at least one scope"):
        new_api_key(_user("admin@example.com", superuser=True), "x", [])


def test_keys_are_unique(_migrated_db):
    owner = _user("admin@example.com", superuser=True)
    keys = {new_api_key(owner, "k", [ApiKeyScope.metrics])[1] for _ in range(20)}
    assert len(keys) == 20


# --- Scraping /metrics ----------------------------------------------------------------


async def test_metrics_accepts_only_a_valid_metrics_key(mclient, auth_headers):
    key = make_key()
    assert await _scrape(mclient, None) == 401
    assert await _scrape(mclient, key) == 200
    # Same prefix, wrong secret.
    assert await _scrape(mclient, key[:-4] + "AAAA") == 401
    assert await _scrape(mclient, "tk_nope_nope") == 401
    # A login token isn't an API key, even a superuser's.
    _update_user("runner@example.com", is_superuser=True)
    r = await mclient.get("/metrics", headers=auth_headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    # Basic auth or a bare key don't work either.
    r = await mclient.get("/metrics", headers={"Authorization": key})
    assert r.status_code == 401


async def test_revoked_key_stops_working(mclient):
    key = make_key()
    assert await _scrape(mclient, key) == 200
    _update_row(key, revoked_at=datetime.now(UTC))
    assert await _scrape(mclient, key) == 401


async def test_expired_key_stops_working(mclient):
    key = make_key(days=30)
    row = _row(key)
    assert row.expires_at is not None
    assert row.expires_at - datetime.now(UTC) > timedelta(days=29)
    assert await _scrape(mclient, key) == 200
    _update_row(key, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert await _scrape(mclient, key) == 401


async def test_key_stops_working_when_owner_loses_superuser(mclient):
    key = make_key("boss@example.com")
    _update_user("boss@example.com", is_superuser=False)
    assert await _scrape(mclient, key) == 401
    _update_user("boss@example.com", is_superuser=True)
    assert await _scrape(mclient, key) == 200
    _update_user("boss@example.com", is_active=False)
    assert await _scrape(mclient, key) == 401


async def test_key_without_metrics_scope_is_refused(mclient):
    key = make_key()
    _update_row(key, scopes=["something-else"])
    assert await _scrape(mclient, key) == 401


async def test_deleting_the_owner_deletes_their_keys(mclient):
    key = make_key("leaving@example.com")
    with sync_session() as s:
        s.delete(s.exec(select(User).where(User.email == "leaving@example.com")).one())
        s.commit()
    assert await _scrape(mclient, key) == 401
    with sync_session() as s:
        assert s.exec(select(ApiKey)).first() is None


async def test_last_used_is_recorded_but_not_on_every_scrape(mclient):
    key = make_key()
    await _scrape(mclient, key)
    first = _row(key).last_used_at
    assert first is not None
    await _scrape(mclient, key)
    assert _row(key).last_used_at == first  # within a minute: no write
    _update_row(key, last_used_at=first - timedelta(minutes=5))
    await _scrape(mclient, key)
    assert _row(key).last_used_at > first


async def test_authenticate_never_raises_on_garbage(_migrated_db):
    from app.core.db import get_async_session

    async for session in get_async_session():
        for junk in ["", " ", "tk_", "tk_x_y", "Bearer x", "tk_" + "a" * 500 + "_b"]:
            assert await authenticate(session, junk, ApiKeyScope.metrics) is None


# --- Superuser endpoints --------------------------------------------------------------


async def test_endpoints_need_a_superuser(client, auth_headers):
    assert (await client.get(KEYS)).status_code == 401
    assert (await client.get(KEYS, headers=auth_headers)).status_code == 403
    r = await client.post(KEYS, headers=auth_headers, json={"name": "p", "scopes": ["metrics"]})
    assert r.status_code == 403


async def test_create_list_and_revoke(client, auth_headers, metrics_app):
    _update_user("runner@example.com", is_superuser=True)
    r = await client.post(
        KEYS,
        headers=auth_headers,
        json={"name": "prometheus", "scopes": ["metrics"], "expires_in_days": 365},
    )
    assert r.status_code == 201, r.text
    created = r.json()
    key = created["key"]
    assert created["name"] == "prometheus" and created["scopes"] == ["metrics"]
    assert created["prefix"] == split_key(key)
    assert created["expires_at"] is not None

    async with AsyncClient(
        transport=ASGITransport(app=metrics_app), base_url="http://t"
    ) as scraper:
        assert await _scrape(scraper, key) == 200

        r = await client.get(KEYS, headers=auth_headers)
        listed = r.json()
        assert [k["prefix"] for k in listed] == [created["prefix"]]
        assert "key" not in listed[0] and "key_hash" not in listed[0]
        assert listed[0]["last_used_at"] is not None

        r = await client.delete(f"{KEYS}/{created['id']}", headers=auth_headers)
        assert r.status_code == 204
        assert await _scrape(scraper, key) == 401
    # Revoking again is fine; revoked keys are hidden unless asked for.
    assert (await client.delete(f"{KEYS}/{created['id']}", headers=auth_headers)).status_code == 204
    assert (await client.get(KEYS, headers=auth_headers)).json() == []
    r = await client.get(KEYS, headers=auth_headers, params={"include_revoked": "true"})
    assert r.json()[0]["revoked_at"] is not None


async def test_create_rejects_bad_input(client, auth_headers):
    _update_user("runner@example.com", is_superuser=True)
    for body in [
        {"name": "p", "scopes": []},
        {"name": "p", "scopes": ["admin"]},
        {"name": "", "scopes": ["metrics"]},
        {"name": "p", "scopes": ["metrics"], "expires_in_days": 0},
    ]:
        r = await client.post(KEYS, headers=auth_headers, json=body)
        assert r.status_code == 422, body


async def test_revoke_unknown_key_404(client, auth_headers):
    _update_user("runner@example.com", is_superuser=True)
    r = await client.delete(f"{KEYS}/00000000-0000-0000-0000-000000000000", headers=auth_headers)
    assert r.status_code == 404


# --- CLI ------------------------------------------------------------------------------


def test_cli_create_prints_only_the_key(_migrated_db, capsys):
    _user("admin@example.com", superuser=True)
    main(["api-key", "admin@example.com", "--name", "prometheus", "--days", "90"])
    key = capsys.readouterr().out.strip()
    assert split_key(key) is not None and "\n" not in key
    assert _row(key).name == "prometheus"


def test_cli_refuses_metrics_key_for_regular_user(_migrated_db):
    _user("regular@example.com")
    with sync_session() as s, pytest.raises(CliError, match="only a superuser"):
        create_api_key(s, "regular@example.com", "prometheus", [ApiKeyScope.metrics], None)
    with pytest.raises(SystemExit, match="only a superuser"):
        main(["api-key", "regular@example.com", "--name", "prometheus"])


def test_cli_list_and_revoke(_migrated_db):
    key = make_key("admin@example.com")
    prefix = split_key(key)
    with sync_session() as s:
        listing = list_api_keys(s)
        assert prefix in listing and "prometheus" in listing and "never used" in listing
        assert key not in listing
        assert revoke_api_key(s, prefix) == f"{prefix} (prometheus) is revoked"
        assert revoke_api_key(s, prefix) == f"{prefix} (prometheus) was already revoked"
        assert list_api_keys(s) == "no API keys"
        assert "revoked" in list_api_keys(s, include_revoked=True)
        with pytest.raises(CliError, match="no API key"):
            revoke_api_key(s, "missing")


async def test_list_shows_owner_email_and_filters_by_name(client, auth_headers):
    _update_user("runner@example.com", is_superuser=True)
    make_key("other-admin@example.com")  # named "prometheus", owned by someone else
    for name in ("Prometheus staging", "grafana", "100%_real"):
        body = {"name": name, "scopes": ["metrics"]}
        r = await client.post(KEYS, headers=auth_headers, json=body)
        assert r.status_code == 201
        assert r.json()["owner_email"] == "runner@example.com"

    r = await client.get(KEYS, headers=auth_headers)
    owners = {k["name"]: k["owner_email"] for k in r.json()}
    assert owners == {
        "prometheus": "other-admin@example.com",
        "Prometheus staging": "runner@example.com",
        "grafana": "runner@example.com",
        "100%_real": "runner@example.com",
    }

    async def names(**params) -> list[str]:
        r = await client.get(KEYS, headers=auth_headers, params=params)
        assert r.status_code == 200, r.text
        return sorted(k["name"] for k in r.json())

    assert await names(name="prom") == ["Prometheus staging", "prometheus"]  # any case
    assert await names(name="GRAFANA") == ["grafana"]
    assert await names(name="nothing") == []
    # LIKE wildcards in the filter match only themselves.
    assert await names(name="%") == ["100%_real"]
    assert await names(name="_") == ["100%_real"]
    r = await client.get(KEYS, headers=auth_headers, params={"name": ""})
    assert r.status_code == 422
