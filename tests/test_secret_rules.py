"""The custom gitleaks rules in .gitleaks.toml catch the secrets this app makes.

gitleaks itself runs in `make secrets-check` and the pre-commit hook (via Docker); these
check the rules' regexes with Python's `re`, which reads them the same way (they use nothing
RE2 and Python disagree on), so a rule that misses a key fails `make check`.
"""

import re
import secrets
import tomllib
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.services.api_keys import KEY_PREFIX

ROOT = Path(__file__).resolve().parent.parent


def rule(rule_id: str) -> tuple[re.Pattern[str], int]:
    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text())
    (found,) = [r for r in config["rules"] if r["id"] == rule_id]
    return re.compile(found["regex"]), found.get("secretGroup", 0)


def secrets_in(rule_id: str, text: str) -> list[str]:
    pattern, group = rule(rule_id)
    return [m.group(group) for m in pattern.finditer(text)]


def api_key(last: str | None = None) -> str:
    """A made-up key shaped as `api_keys.create` makes them, optionally ending in `last`."""
    secret = secrets.token_urlsafe(32)
    if last is not None:
        secret = secret[:-1] + last
    return f"{KEY_PREFIX}_{secrets.token_hex(6)}_{secret}"


@pytest.mark.parametrize("last", [None, "-", "_", "a", "Z", "0"])
@pytest.mark.parametrize(
    "around",
    ["{}", "{}\n", "key = {}\n", 'X_API_KEY="{}"', "'{}'", "Bearer {} more", "`{}`."],
)
def test_the_api_key_rule_catches_every_key(last: str | None, around: str) -> None:
    # token_urlsafe can end in "-", after which a trailing \b never matches.
    key = api_key(last)
    assert secrets_in("terminator-api-key", around.format(key)) == [key]


def test_the_api_key_rule_skips_what_isnt_a_key() -> None:
    key = api_key()
    for text in [key[:-1], key + "x", key + "-", "x" + key, "tk_<prefix>_<secret>"]:
        assert secrets_in("terminator-api-key", text) == [], text


def test_the_fernet_rule_catches_a_key() -> None:
    key = Fernet.generate_key().decode()
    for text in [f"TOKEN_ENCRYPTION_KEY={key}", f'token_encryption_key: "{key}"\n']:
        assert secrets_in("fernet-key", text) == [key]
