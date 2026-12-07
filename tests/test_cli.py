from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlmodel import select

from app.cli import CliError, main, mint_access_token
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
