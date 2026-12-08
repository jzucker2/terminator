from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlmodel import select

from app.cli import CliError, main, mint_access_token, set_superuser
from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import decode_token
from app.models import User


def _register(email: str, active: bool = True) -> User:
    user = User(email=email, hashed_password="x", is_active=active)
    with sync_session() as s:
        s.add(user)
        s.commit()
        return user


def _claims(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


def test_token_for_only_user():
    user = _register("solo@example.com")
    with sync_session() as s:
        token = mint_access_token(s)
    assert decode_token(token, "access") == user.id
    claims = _claims(token)
    minutes = get_settings().access_token_expire_minutes
    assert claims["exp"] - claims["iat"] == minutes * 60


def test_token_by_email_case_insensitive():
    _register("a@example.com")
    b = _register("b@example.com")
    with sync_session() as s:
        token = mint_access_token(s, "B@Example.com")
    assert decode_token(token, "access") == b.id


def test_custom_lifetime():
    _register("solo@example.com")
    with sync_session() as s:
        token = mint_access_token(s, minutes=600)
    claims = _claims(token)
    assert claims["exp"] - claims["iat"] == 600 * 60


@pytest.mark.parametrize(
    ("emails", "arg", "message"),
    [
        ([], None, "no users yet"),
        (["a@example.com", "b@example.com"], None, "2 users exist"),
        (["a@example.com"], "nobody@example.com", "no user with email"),
    ],
)
def test_errors(emails, arg, message):
    for email in emails:
        _register(email)
    with sync_session() as s, pytest.raises(CliError, match=message):
        mint_access_token(s, arg)


def test_inactive_user_refused():
    _register("off@example.com", active=False)
    with sync_session() as s, pytest.raises(CliError, match="inactive"):
        mint_access_token(s)


def test_main_prints_only_the_token(capsys):
    user = _register("solo@example.com")
    main(["token", "--minutes", "5"])
    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    assert decode_token(out, "access") == user.id
    assert _claims(out)["exp"] <= (datetime.now(UTC) + timedelta(minutes=5)).timestamp() + 1


def test_main_reports_errors():
    with pytest.raises(SystemExit, match="error: no users yet"):
        main(["token"])
    with pytest.raises(SystemExit):
        main(["token", "--minutes", "0"])


async def test_minted_token_works_on_api(client):
    _register("solo@example.com")
    with sync_session() as s:
        token = mint_access_token(s)
        email = s.exec(select(User)).one().email
    r = await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json()["email"] == email


# --- superuser ------------------------------------------------------------------------


def _is_superuser(email: str) -> bool:
    with sync_session() as s:
        return s.exec(select(User).where(User.email == email)).one().is_superuser


def test_grant_and_remove_superuser():
    _register("boss@example.com")
    with sync_session() as s:
        assert set_superuser(s, "Boss@Example.com", True) == "boss@example.com is now a superuser"
    assert _is_superuser("boss@example.com")
    with sync_session() as s:
        assert set_superuser(s, "boss@example.com", True).endswith("is already a superuser")
        assert set_superuser(s, "boss@example.com", False).endswith("is no longer a superuser")
        assert set_superuser(s, "boss@example.com", False).endswith("was not a superuser")
    assert not _is_superuser("boss@example.com")


def test_superuser_unknown_email():
    with sync_session() as s, pytest.raises(CliError, match="no user with email"):
        set_superuser(s, "nobody@example.com", True)


def test_superuser_not_granted_to_inactive_but_can_be_removed():
    _register("off@example.com", active=False)
    with sync_session() as s, pytest.raises(CliError, match="inactive"):
        set_superuser(s, "off@example.com", True)
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == "off@example.com")).one()
        user.is_superuser = True
        s.add(user)
        s.commit()
        assert set_superuser(s, "off@example.com", False).endswith("is no longer a superuser")


def test_main_superuser(capsys):
    _register("boss@example.com")
    main(["superuser", "boss@example.com"])
    assert capsys.readouterr().out.strip() == "boss@example.com is now a superuser"
    main(["superuser", "boss@example.com", "--remove"])
    assert capsys.readouterr().out.strip() == "boss@example.com is no longer a superuser"
    with pytest.raises(SystemExit):
        main(["superuser"])  # email is required


async def test_superuser_unlocks_all_users_jobs(client, queue):
    _register("boss@example.com")
    with sync_session() as s:
        token = mint_access_token(s)
    headers = {"Authorization": f"Bearer {token}"}
    params = {"all_users": "true"}
    assert (await client.get("/api/v1/jobs", headers=headers, params=params)).status_code == 403
    with sync_session() as s:
        set_superuser(s, "boss@example.com", True)
    # No new token needed: the flag is read from the database on each request.
    assert (await client.get("/api/v1/jobs", headers=headers, params=params)).status_code == 200
