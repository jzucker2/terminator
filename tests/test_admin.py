"""Sign-up modes and invites, login rate limits, "log out everywhere", the admin pages and
API, the auth metrics, create-user, and the phone icons."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.cli import CliError, create_user, main, set_password
from app.cli import signups as cli_signups
from app.core.config import Settings, get_settings
from app.core.db import get_async_engine, sync_session
from app.models import Device, Invite, User
from app.models.device import DevicePlatform
from app.services import app_links, users
from tests.test_web import csrf, other_client, signup

API = "/api/v1"
PASSWORD = "hunter2hunter2"


def _set(monkeypatch, **values) -> None:
    for key, value in values.items():
        monkeypatch.setattr(get_settings(), key, value)


async def _register(client, email: str, **extra) -> int:
    body = {"email": email, "password": PASSWORD, **extra}
    return (await client.post(f"{API}/auth/register", json=body)).status_code


async def _login(client, email: str, password: str = PASSWORD):
    return await client.post(f"{API}/auth/login", data={"username": email, "password": password})


async def _headers(client, email: str) -> dict[str, str]:
    r = await _login(client, email)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _make_superuser(email: str) -> None:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        user.is_superuser = True
        s.add(user)
        s.commit()


@pytest.fixture
async def admin(client) -> dict[str, str]:
    assert await _register(client, "admin@example.com") == 201
    _make_superuser("admin@example.com")
    return await _headers(client, "admin@example.com")


# --- Sign-up modes and invites ------------------------------------------------------------


async def test_signups_closed(client, monkeypatch):
    _set(monkeypatch, signups="closed")
    assert await _register(client, "a@example.com") == 403
    r = await client.get("/register")
    assert "Sign-ups are closed" in r.text and "Create account" not in r.text
    assert "Sign up</a>" not in (await client.get("/login")).text


async def test_invites(client, admin, monkeypatch):
    _set(monkeypatch, signups="invite")
    assert await _register(client, "a@example.com") == 403  # no code

    r = await client.post(f"{API}/admin/invites", json={"note": "Ada"}, headers=admin)
    assert r.status_code == 201
    invite = r.json()
    assert invite["code"].startswith("inv_") and invite["note"] == "Ada"
    # The code as a link for the phone app, for this server as the request reached it.
    assert invite["link"] == app_links.signup_link("http://test", invite["code"])
    with sync_session() as s:
        assert invite["code"] not in s.exec(select(Invite)).one().code_hash  # only the hash

    assert await _register(client, "a@example.com", invite_code="inv_wrong") == 403
    assert await _register(client, "a@example.com", invite_code=invite["code"]) == 201
    assert await _register(client, "b@example.com", invite_code=invite["code"]) == 403  # used

    r = await client.get(f"{API}/admin/invites", headers=admin)
    assert r.json()[0]["used_by_email"] == "a@example.com"

    # Expired and withdrawn codes don't work either.
    r = await client.post(f"{API}/admin/invites", json={}, headers=admin)
    expired = r.json()
    with sync_session() as s:
        row = s.get(Invite, expired["id"])
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        s.add(row)
        s.commit()
    assert await _register(client, "c@example.com", invite_code=expired["code"]) == 403
    r = await client.post(f"{API}/admin/invites", json={}, headers=admin)
    withdrawn = r.json()
    r = await client.delete(f"{API}/admin/invites/{withdrawn['id']}", headers=admin)
    assert r.status_code == 204
    assert await _register(client, "c@example.com", invite_code=withdrawn["code"]) == 403


async def test_two_copies_of_one_signup_at_once_make_one_account(client, monkeypatch):
    """Both pass the "taken?" check before either is stored: the second insert meets the
    unique email and is a 409 as if the check had seen it (not a 500), so a phone retrying a
    sign-up whose answer was lost always gets an answer it handles."""

    async def not_seen(session, email):
        return False

    monkeypatch.setattr(users, "email_taken", not_seen)
    assert await _register(client, "a@example.com") == 201
    assert await _register(client, "a@example.com") == 409
    with sync_session() as s:
        assert len(s.exec(select(User)).all()) == 1


async def test_who_may_sign_up_is_public(client, monkeypatch):
    """GET /auth/signups needs no login: a sign-up screen asks before it shows itself."""
    for mode in ("open", "invite", "closed"):
        _set(monkeypatch, signups=mode)
        r = await client.get(f"{API}/auth/signups")
        assert r.status_code == 200 and r.json() == {"signups": mode}


async def test_a_superuser_chooses_who_may_sign_up_without_a_restart(client, admin, monkeypatch):
    """PATCH /admin/signups applies at once, to the API and the pages alike, over SIGNUPS;
    null goes back to SIGNUPS."""
    _set(monkeypatch, signups="closed")
    r = await client.get(f"{API}/admin/signups", headers=admin)
    assert r.json() == {"signups": "closed", "source": "setting", "setting": "closed"}
    assert await _register(client, "a@example.com") == 403

    r = await client.patch(f"{API}/admin/signups", json={"signups": "open"}, headers=admin)
    assert r.status_code == 200
    assert r.json() == {"signups": "open", "source": "admin", "setting": "closed"}
    assert (await client.get(f"{API}/auth/signups")).json() == {"signups": "open"}
    assert "Sign up</a>" in (await client.get("/login")).text
    assert await _register(client, "a@example.com") == 201

    await client.patch(f"{API}/admin/signups", json={"signups": "invite"}, headers=admin)
    assert await _register(client, "b@example.com") == 403  # no code
    assert 'name="invite_code"' in (await client.get("/register")).text

    r = await client.patch(f"{API}/admin/signups", json={"signups": None}, headers=admin)
    assert r.json() == {"signups": "closed", "source": "setting", "setting": "closed"}
    assert await _register(client, "b@example.com") == 403
    # Only superusers, and only known modes.
    r = await client.patch(f"{API}/admin/signups", json={"signups": "anyone"}, headers=admin)
    assert r.status_code == 422
    user = await _headers(client, "a@example.com")
    assert (await client.get(f"{API}/admin/signups", headers=user)).status_code == 403
    r = await client.patch(f"{API}/admin/signups", json={"signups": "open"}, headers=user)
    assert r.status_code == 403


async def test_admin_page_chooses_who_may_sign_up(client, monkeypatch):
    _set(monkeypatch, signups="invite")
    await _web_superuser(client, monkeypatch)
    page = (await client.get("/admin")).text
    assert "the SIGNUPS setting" in page
    assert 'value="setting" checked' in page and "(now <strong>invite</strong>)" in page

    r = await client.post("/admin/signups", data={"signups": "closed", "csrf": csrf(client)})
    assert r.status_code == 303 and r.headers["location"] == "/admin?msg=signups_saved#signups"
    page = (await client.get("/admin")).text
    assert 'value="closed" checked' in page and "Sign-ups are <strong>closed</strong>" in page
    assert (await client.get(f"{API}/auth/signups")).json() == {"signups": "closed"}

    r = await client.post("/admin/signups", data={"signups": "setting", "csrf": csrf(client)})
    assert r.status_code == 303
    assert (await client.get(f"{API}/auth/signups")).json() == {"signups": "invite"}
    r = await client.post("/admin/signups", data={"signups": "anyone", "csrf": csrf(client)})
    assert r.status_code == 400
    r = await client.post("/admin/signups", data={"signups": "open"})  # no CSRF token
    assert r.status_code == 403
    assert (await client.get(f"{API}/auth/signups")).json() == {"signups": "invite"}


async def _web_superuser(client, monkeypatch) -> None:
    """A superuser logged in to the web app (signed up while sign-ups were open), then
    SIGNUPS=invite."""
    _set(monkeypatch, signups="open")
    await signup(client)
    _make_superuser("runner@example.com")
    _set(monkeypatch, signups="invite")


def test_the_signups_command_shows_and_chooses(monkeypatch, capsys):
    _set(monkeypatch, signups="invite")
    main(["signups"])
    assert capsys.readouterr().out == "sign-ups are invite (the SIGNUPS setting)\n"
    main(["signups", "open"])
    assert "sign-ups are open (chosen on Admin" in capsys.readouterr().out
    main(["signups"])
    assert "sign-ups are open (chosen" in capsys.readouterr().out
    main(["signups", "setting"])
    assert capsys.readouterr().out == "sign-ups are invite (the SIGNUPS setting)\n"
    with pytest.raises(SystemExit):
        main(["signups", "anyone"])  # argparse refuses it
    with sync_session() as s, pytest.raises(CliError):
        cli_signups(s, "anyone")


async def test_a_failed_invite_signup_creates_no_account(client, monkeypatch):
    _set(monkeypatch, signups="invite")
    await _register(client, "a@example.com", invite_code="inv_wrong")
    with sync_session() as s:
        assert s.exec(select(User)).first() is None


async def test_gui_invite_signup(client, admin, monkeypatch, app):
    _set(monkeypatch, signups="invite")
    r = await client.post(f"{API}/admin/invites", json={}, headers=admin)
    code = r.json()["code"]
    async with await other_client(app) as gui:
        r = await gui.get("/register")
        assert 'name="invite_code"' in r.text
        data = {"email": "g@example.com", "password": PASSWORD, "confirm": PASSWORD}
        r = await gui.post("/register", data={**data, "invite_code": "nope", "csrf": csrf(gui)})
        assert r.status_code == 400 and "invite code" in r.text
        r = await gui.post("/register", data={**data, "invite_code": code, "csrf": csrf(gui)})
        assert r.status_code == 303


# --- Rate limits -----------------------------------------------------------------------------


async def test_failed_logins_are_limited_per_email(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_email=3)
    await _register(client, "a@example.com")
    for _ in range(3):
        assert (await _login(client, "a@example.com", "wrong-password")).status_code == 401
    r = await _login(client, "a@example.com")  # even the right password, for now
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert (await _login(client, "other@example.com", "x")).status_code == 401  # others fine


async def test_a_good_login_clears_the_count(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_email=3)
    await _register(client, "a@example.com")
    for _ in range(2):
        await _login(client, "a@example.com", "wrong-password")
    assert (await _login(client, "a@example.com")).status_code == 200
    for _ in range(2):
        await _login(client, "a@example.com", "wrong-password")
    assert (await _login(client, "a@example.com")).status_code == 200


async def test_failed_logins_are_limited_per_ip(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_ip=4)
    for i in range(4):
        await _login(client, f"u{i}@example.com", "wrong-password")
    assert (await _login(client, "u9@example.com", "wrong-password")).status_code == 429


async def test_gui_login_is_limited_too(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_email=2)
    await signup(client)
    client.cookies.delete("terminator_session")
    data = {"email": "runner@example.com", "password": "wrong-password"}
    for _ in range(2):
        r = await client.post("/login", data={**data, "csrf": csrf(client)})
        assert r.status_code == 400
    r = await client.post("/login", data={**data, "password": PASSWORD, "csrf": csrf(client)})
    assert r.status_code == 429 and "Too many failed logins" in r.text
    assert "retry-after" in r.headers


async def test_overlapping_failed_logins_cannot_slip_past_the_limit(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_email=3)
    await _register(client, "a@example.com")
    burst = await asyncio.gather(
        *(_login(client, "a@example.com", "wrong-password") for _ in range(8))
    )
    assert sorted(r.status_code for r in burst) == [401] * 3 + [429] * 5


async def test_retrying_a_locked_email_does_not_use_up_the_address(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_email=2, login_max_failures_per_ip=5)
    await _register(client, "a@example.com")
    await _register(client, "b@example.com")
    for _ in range(2):
        await _login(client, "a@example.com", "wrong-password")
    for _ in range(10):  # a's email is locked; these are refused
        assert (await _login(client, "a@example.com", "wrong-password")).status_code == 429
    assert (await _login(client, "b@example.com")).status_code == 200  # the address isn't


async def test_email_spellings_share_one_login_limit(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_email=2)
    await _register(client, "a@example.com")
    await _login(client, " a@example.com", "wrong-password")
    await _login(client, "A@Example.com ", "wrong-password")
    assert (await _login(client, "a@example.com")).status_code == 429


async def test_good_logins_do_not_use_up_the_address_limit(client, monkeypatch):
    _set(monkeypatch, login_max_failures_per_ip=2)
    await _register(client, "a@example.com")
    for _ in range(5):
        assert (await _login(client, "a@example.com")).status_code == 200


async def test_gui_signup_limit_sends_retry_after(client, monkeypatch):
    _set(monkeypatch, signups_per_ip_per_hour=0)
    await client.get("/register")
    data = {"email": "g@example.com", "password": PASSWORD, "confirm": PASSWORD}
    r = await client.post("/register", data={**data, "csrf": csrf(client)})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


async def test_signups_are_limited_per_ip(client, monkeypatch):
    _set(monkeypatch, signups_per_ip_per_hour=2)
    assert await _register(client, "a@example.com") == 201
    assert await _register(client, "a@example.com") == 409  # failed attempts count too
    assert await _register(client, "b@example.com") == 429


# --- Log out everywhere ----------------------------------------------------------------------


async def test_logout_all_ends_every_token(client):
    await _register(client, "a@example.com")
    r = await _login(client, "a@example.com")
    tokens = r.json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 200

    assert (await client.post(f"{API}/auth/logout-all", headers=headers)).status_code == 204
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 401
    fresh = await _headers(client, "a@example.com")  # logging in again works
    assert (await client.get(f"{API}/users/me", headers=fresh)).status_code == 200


async def test_overlapping_logouts_each_move_the_epoch(client):
    await _register(client, "a@example.com")
    async with AsyncSession(get_async_engine()) as one, AsyncSession(get_async_engine()) as two:
        stmt = select(User).where(User.email == "a@example.com")
        first = (await one.exec(stmt)).one()
        second = (await two.exec(stmt)).one()  # both loaded at epoch 0
        await users.log_out_everywhere(one, first)
        await users.log_out_everywhere(two, second)
        assert (first.session_epoch, second.session_epoch) == (1, 2)


async def test_gui_logout_everywhere_and_password_change(client, app):
    await signup(client)
    async with await other_client(app) as phone:
        await phone.get("/login")
        await phone.post(
            "/login",
            data={"email": "runner@example.com", "password": PASSWORD, "csrf": csrf(phone)},
        )
        assert (await phone.get("/settings")).status_code == 200

        # A password change ends the phone's login, but not this browser's.
        data = {"current": PASSWORD, "new": "new-password-1", "confirm": "new-password-1"}
        r = await client.post("/settings/password", data={**data, "csrf": csrf(client)})
        assert r.headers["location"] == "/settings?msg=password_changed"
        assert (await client.get("/settings")).status_code == 200
        assert (await phone.get("/settings")).status_code == 303

    # Log out everywhere ends this one too.
    r = await client.post("/settings/logout-all", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/login?msg=logged_out_everywhere"
    assert (await client.get("/settings")).status_code == 303


async def test_tokens_from_before_epochs_still_work(client):
    """Tokens issued before this release carry no epoch; they count as 0, like every user."""
    import jwt

    from app.core.security import create_token

    await _register(client, "a@example.com")
    with sync_session() as s:
        user = s.exec(select(User)).one()
    token = create_token(user.id, "access", timedelta(minutes=5))
    claims = jwt.decode(token, options={"verify_signature": False})
    del claims["ep"]
    settings = get_settings()
    old = jwt.encode(claims, settings.secret_key.get_secret_value(), settings.jwt_algorithm)
    r = await client.get(f"{API}/users/me", headers={"Authorization": f"Bearer {old}"})
    assert r.status_code == 200


# --- Admin -------------------------------------------------------------------------------------


async def test_admin_api(client, admin):
    await _register(client, "a@example.com")
    user_headers = await _headers(client, "a@example.com")
    assert (await client.get(f"{API}/admin/users", headers=user_headers)).status_code == 403

    r = await client.get(f"{API}/admin/users", headers=admin)
    listed = {u["email"]: u for u in r.json()}
    assert set(listed) == {"admin@example.com", "a@example.com"}
    assert listed["a@example.com"]["strava_athlete"] is None
    assert listed["a@example.com"]["activity_count"] == 0
    target = listed["a@example.com"]["id"]

    r = await client.patch(f"{API}/admin/users/{target}", json={"is_active": False}, headers=admin)
    assert r.status_code == 200 and r.json()["is_active"] is False
    assert (await client.get(f"{API}/users/me", headers=user_headers)).status_code == 401
    assert (await _login(client, "a@example.com")).status_code == 403

    await client.patch(f"{API}/admin/users/{target}", json={"is_active": True}, headers=admin)
    user_headers = await _headers(client, "a@example.com")
    r = await client.post(f"{API}/admin/users/{target}/logout-all", headers=admin)
    assert r.status_code == 204
    assert (await client.get(f"{API}/users/me", headers=user_headers)).status_code == 401

    me = listed["admin@example.com"]["id"]
    r = await client.patch(f"{API}/admin/users/{me}", json={"is_active": False}, headers=admin)
    assert r.status_code == 409
    # Superuser rights can't be granted here (only from the CLI): the field is ignored.
    r = await client.patch(
        f"{API}/admin/users/{target}", json={"is_active": True, "is_superuser": True}, headers=admin
    )
    assert r.status_code == 200 and r.json()["is_superuser"] is False


async def test_admin_page(client):
    await signup(client)
    async with await other_client(client._transport.app) as other:  # type: ignore[attr-defined]
        await signup(other, "other@example.com")
        assert (await other.get("/admin")).status_code == 403
    assert 'href="/admin"' not in (await client.get("/settings")).text

    _make_superuser("runner@example.com")
    r = await client.get("/admin")
    assert r.status_code == 200 and "other@example.com" in r.text
    assert 'href="/admin" class="admin-link" aria-current="page"' in r.text
    with sync_session() as s:
        other_id = s.exec(select(User).where(User.email == "other@example.com")).one().id
        me = s.exec(select(User).where(User.email == "runner@example.com")).one().id

    assert "Make superuser" not in r.text
    r = await client.post(
        f"/admin/users/{other_id}", data={"action": "deactivate", "csrf": csrf(client)}
    )
    assert r.headers["location"] == "/admin?msg=user_updated"
    with sync_session() as s:
        other = s.get(User, other_id)
        assert other is not None and not other.is_active and not other.is_superuser
    r = await client.post(
        f"/admin/users/{other_id}", data={"action": "make_superuser", "csrf": csrf(client)}
    )
    assert r.status_code == 400
    r = await client.post(f"/admin/users/{me}", data={"action": "deactivate", "csrf": csrf(client)})
    assert r.status_code == 409 and "can&#39;t deactivate yourself" in r.text

    r = await client.post("/admin/invites", data={"note": "Bo", "days": "3", "csrf": csrf(client)})
    assert r.status_code == 200 and 'value="inv_' in r.text
    # Beside the code: it as a link for the phone app, and its QR code.
    assert 'value="terminator://signup?v=1&amp;server=http%3A%2F%2Ftest&amp;code=inv_' in r.text
    assert "scan it with the phone app to sign up" in r.text
    assert r.headers["cache-control"] == "no-store"
    with sync_session() as s:
        invite = s.exec(select(Invite)).one()
    r = await client.post(f"/admin/invites/{invite.id}/delete", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=invite_withdrawn#invites"


# --- Metrics ---------------------------------------------------------------------------------


async def test_auth_metrics(_migrated_db, queue):
    from app.main import create_app
    from app.worker.queue import get_redis
    from tests.test_api_keys import make_key

    app = create_app(Settings(metrics_enabled=True))  # type: ignore[call-arg]
    app.dependency_overrides[get_redis] = lambda: queue.connection
    key = make_key()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, "a@example.com")
        await _login(c, "a@example.com")
        await _login(c, "a@example.com", "wrong-password")
        pair = {"code": "AAAA-AAAA-AAAA", "device": {"name": "Phone", "platform": "ios"}}
        await c.post("/api/v1/auth/device-pair", json=pair)  # a wrong QR code
        body = (await c.get("/metrics", headers={"Authorization": f"Bearer {key}"})).text
    assert 'terminator_auth_logins_total{component="api",result="success",via="api"} 1.0' in body
    assert 'terminator_auth_logins_total{component="api",result="failure",via="api"} 1.0' in body
    assert (
        'terminator_auth_logins_total{component="api",result="failure",via="pairing"} 1.0' in body
    )
    assert (
        'terminator_auth_logins_total{component="api",result="success",via="pairing"} 0.0' in body
    )
    assert (
        'terminator_auth_logins_total{component="api",result="rate_limited",via="web"} 0.0' in body
    )
    assert 'terminator_auth_signups_total{component="api",result="success"} 1.0' in body
    assert 'terminator_users{component="api",state="active"} 2.0' in body  # a@ and the key's owner
    assert 'terminator_users{component="api",state="inactive"} 0.0' in body
    assert 'terminator_superusers{component="api"} 1.0' in body
    assert 'terminator_strava_accounts{component="api"} 0.0' in body


# --- CLI and icons -----------------------------------------------------------------------------


def test_cli_create_user(_migrated_db):
    with sync_session() as s:
        assert create_user(s, "Boss@Example.com", PASSWORD, "Boss", True) == (
            "created boss@example.com (superuser)"
        )
        with pytest.raises(CliError, match="already registered"):
            create_user(s, "boss@example.com", PASSWORD, None, False)
        with pytest.raises(CliError, match="8 to 128"):
            create_user(s, "x@example.com", "short", None, False)
        user = s.exec(select(User).where(User.email == "boss@example.com")).one()
    assert user.is_superuser and user.full_name == "Boss"


async def test_cli_set_password_ends_logins(client):
    await _register(client, "a@example.com")
    tokens = (await _login(client, "a@example.com")).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == "a@example.com")).one()
        s.add(
            Device(
                user_id=user.id,
                name="Phone",
                platform=DevicePlatform.ios,
                last_seen_at=datetime.now(UTC),
            )
        )
        s.commit()
        assert set_password(s, "A@Example.com", "new-password-1") == (
            "password set for a@example.com; their logins have ended"
        )
        assert s.exec(select(Device)).all() == []

    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 401
    assert (await _login(client, "a@example.com")).status_code == 401  # the old password
    assert (await _login(client, "a@example.com", "new-password-1")).status_code == 200


def test_cli_set_password_errors(_migrated_db):
    with sync_session() as s:
        create_user(s, "a@example.com", PASSWORD, None, False)
        with pytest.raises(CliError, match="no user"):
            set_password(s, "nobody@example.com", "new-password-1")
        with pytest.raises(CliError, match="8 to 128"):
            set_password(s, "a@example.com", "short")
        user = s.exec(select(User).where(User.email == "a@example.com")).one()
        assert user.session_epoch == 0  # a refused one changes nothing


def test_cli_set_password_reads_stdin(_migrated_db, monkeypatch, capsys):
    import io

    with sync_session() as s:
        create_user(s, "a@example.com", PASSWORD, None, False)
    monkeypatch.setattr("sys.stdin", io.StringIO("new-password-1\n"))
    main(["set-password", "a@example.com"])
    assert capsys.readouterr().out == "password set for a@example.com; their logins have ended\n"
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == "a@example.com")).one()
        assert user.session_epoch == 1


async def test_phone_icons(client):
    for path in ("/static/apple-touch-icon.png", "/static/icon-192.png", "/static/icon-512.png"):
        r = await client.get(path)
        assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n", path
    r = await client.get("/apple-touch-icon.png")
    assert r.status_code == 301 and r.headers["location"] == "/static/apple-touch-icon.png"
    r = await client.get("/static/manifest.webmanifest")
    assert r.json()["icons"][0]["src"] == "/static/icon-192.png"
    page = (await client.get("/login")).text
    assert 'rel="apple-touch-icon"' in page and 'rel="manifest"' in page
