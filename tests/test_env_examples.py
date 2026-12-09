"""The two env examples (.env.example for development, docs/deploy/env.example for servers) stay
in step with Settings: every setting someone may want to change is in both (set, or commented
out with its default), nothing in them is a setting that doesn't exist, and a commented-out
value is the real default."""

import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = {"dev": ROOT / ".env.example", "deploy": ROOT / "docs" / "deploy" / "env.example"}
# `KEY=value` or `# KEY=value` (a setting left at its default); prose comments don't match.
LINE = re.compile(r"^(#\s*)?([A-Z][A-Z0-9_]*)=(.*)$")

# Settings that aren't for operators to change, so neither example lists them: fixed by the app,
# set by the image build, or only for tests.
INTERNAL = {
    "PROJECT_NAME",
    "API_V1_PREFIX",  # clients and the Strava callback URL rely on /api/v1
    "JWT_ALGORITHM",
    "REFRESH_TOKEN_EXPIRE_DAYS",
    "QUEUE_NAME",
    "CORS_ORIGINS",
    "STRAVA_SCOPES",
    "BUILD_SHA",  # set by the image build (Dockerfile)
    "BUILD_DATE",
}
# Settings one example leaves out on purpose.
NOT_IN = {
    # docs/deploy/compose.yaml builds these from POSTGRES_* and its service names.
    "deploy": {"DATABASE_URL", "REDIS_URL"},
    "dev": set(),
}
# Not Settings fields, but read by something else: Compose, Postgres, uvicorn.
OTHERS = {
    "dev": {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"},
    "deploy": {
        "TERMINATOR_VERSION",
        "API_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "FORWARDED_ALLOW_IPS",
    },
}
FIELDS = {name.upper(): field for name, field in Settings.model_fields.items()}


def _entries(path: Path) -> dict[str, tuple[bool, str]]:
    """Each setting named in an example: whether it's commented out, and its value."""
    found: dict[str, tuple[bool, str]] = {}
    for raw in path.read_text().splitlines():
        if match := LINE.match(raw.strip()):
            commented, key, value = bool(match.group(1)), match.group(2), match.group(3)
            found[key] = (commented, value.split(" #")[0].strip())
    return found


@pytest.mark.parametrize("example", EXAMPLES)
def test_every_setting_is_in_the_example(example):
    named = set(_entries(EXAMPLES[example]))
    wanted = set(FIELDS) - INTERNAL - NOT_IN[example]
    assert sorted(wanted - named) == [], (
        f"{EXAMPLES[example].name} is missing these settings: add them (commented out with "
        "their default if they're optional), or list them in INTERNAL / NOT_IN with why"
    )


@pytest.mark.parametrize("example", EXAMPLES)
def test_the_example_names_only_real_settings(example):
    named = set(_entries(EXAMPLES[example]))
    unknown = named - set(FIELDS) - OTHERS[example]
    assert sorted(unknown) == [], f"{EXAMPLES[example].name} names settings that don't exist"
    assert sorted(named & (INTERNAL | NOT_IN[example])) == []


def _default(field: Any) -> Any:
    return field.default_factory() if field.default_factory else field.default


def test_required_settings_shown_commented_out_are_skipped(tmp_path, monkeypatch):
    # e.g. a server example showing `# STRAVA_CLIENT_ID=12345` as a hint: there's no default to
    # compare it with, so it's not "a wrong default".
    example = tmp_path / "env.example"
    example.write_text("# STRAVA_CLIENT_ID=12345\n# LOGIN_WINDOW_S=900\n")
    monkeypatch.setitem(EXAMPLES, "dev", example)
    test_commented_out_values_are_the_defaults("dev")


@pytest.mark.parametrize("example", EXAMPLES)
def test_commented_out_values_are_the_defaults(example):
    """`# KEY=value` means "left at its default", so the value shown must be the default.
    (Settings without a default, or whose default is None, show an example value instead.)"""
    wrong = {}
    for key, (commented, value) in _entries(EXAMPLES[example]).items():
        field = FIELDS.get(key)
        if not commented or not value or field is None:
            continue
        # Required settings have no default (Pydantic's PydanticUndefined, not None).
        if field.is_required() or _default(field) is None:
            continue
        if TypeAdapter(field.annotation).validate_python(value) != _default(field):
            wrong[key] = (value, _default(field))
    assert wrong == {}, "commented-out value, real default"
