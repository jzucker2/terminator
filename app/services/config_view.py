"""What Admin > Settings shows: every setting with its value, default and where the value came
from, and the server switches superusers change. Never a secret's value: secrets (and URLs
with a password in them) show only whether they're set.

The descriptions are the comments above each field in app/core/config.py, read the same way
as for the docs site's Settings page (docs/_ext/generate.py uses `setting_comments` too).
"""

import ast
import inspect
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from pydantic import SecretStr
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import config
from app.core.config import Settings
from app.models import ServerSetting, User
from app.services import server_settings

# Settings that hold a password or a key without being a SecretStr (a URL with one in it), so
# shown only as set or not; SecretStr ones are hidden by their type. tests/test_admin_settings.py
# makes every new setting either a SecretStr, in here, or in its list of ones safe to show.
HIDDEN = frozenset({"database_url", "redis_url"})

# Where a value came from.
DEFAULT = "default"
ENVIRONMENT = "environment"
ENV_FILE = ".env file"


def setting_comments(source: str) -> dict[str, tuple[str, str]]:
    """Each Settings field's (section, description), from config.py's comments: the comment
    block right above a field describes it (a field right below another, with no comment of
    its own, shares that one); a one- or two-word comment line on its own starts a section."""
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    lines = source.splitlines()
    found: dict[str, tuple[str, str]] = {}
    section, previous_line, previous_text = "General", -2, ""
    for node in cls.body:
        if not (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
            continue
        line = node.lineno - 1
        block: list[str] = []
        i = line - 1
        while i >= 0 and lines[i].strip().startswith("#"):
            block.insert(0, lines[i].strip().lstrip("#").strip())
            i -= 1
        if block and re.fullmatch(r"[A-Z][\w-]*( [\w-]+)?", block[0]):
            section = block.pop(0)
        if block:
            text = " ".join(block)
        elif previous_line == line - 1:
            text = previous_text  # shares the comment of the field just above
        else:
            text = ""
        found[node.target.id] = (section, text)
        previous_line, previous_text = node.end_lineno - 1 if node.end_lineno else line, text
    return found


@lru_cache
def _comments() -> dict[str, tuple[str, str]]:
    return setting_comments(inspect.getsource(config))


def shown(value: Any) -> str:
    """A value as the page (and the docs) show it."""
    if value is None:
        return "unset"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, list):
        return json.dumps(value)
    return str(value)


def _default(field: FieldInfo) -> Any:
    if field.default is PydanticUndefined and field.default_factory is None:
        return PydanticUndefined
    return field.get_default(call_default_factory=True)


@dataclass(frozen=True)
class SettingRow:
    env: str  # the environment variable, e.g. TIMEZONE
    section: str
    description: str
    value: str  # for a hidden one, only "set" or "not set"
    default: str  # "required" for one without a default
    source: str  # DEFAULT, ENVIRONMENT or ENV_FILE
    changed: bool  # differs from its default (always for a required one)
    hidden: bool


def is_hidden(name: str, field: FieldInfo) -> bool:
    return name in HIDDEN or "SecretStr" in str(field.annotation)


def setting_rows(
    settings: Settings, environ: Mapping[str, str] | None = None
) -> dict[str, list[SettingRow]]:
    """Every setting, by section, in the order Settings declares them. `environ` is the
    process's environment unless given (never a default value: the docs show signatures)."""
    present = {key.upper() for key in (os.environ if environ is None else environ)}
    sections: dict[str, list[SettingRow]] = {}
    for name, field in Settings.model_fields.items():
        section, text = _comments().get(name, ("General", ""))
        env = name.upper()
        value = getattr(settings, name)
        default = _default(field)
        if name not in settings.model_fields_set:
            source = DEFAULT
        else:
            source = ENVIRONMENT if env in present else ENV_FILE
        hidden = is_hidden(name, field)
        if hidden:
            unset = value is None or (isinstance(value, SecretStr) and not value.get_secret_value())
            value_text = "not set" if unset else "set"
            default_text = "required" if default is PydanticUndefined else "(hidden)"
        else:
            value_text = shown(value)
            default_text = "required" if default is PydanticUndefined else shown(default)
        changed = default is PydanticUndefined or value != default
        sections.setdefault(section, []).append(
            SettingRow(env, section, text, value_text, default_text, source, changed, hidden)
        )
    return sections


@dataclass(frozen=True)
class SwitchRow:
    key: str
    description: str
    value: str
    default: str
    changed: bool
    updated_at: datetime | None  # when a superuser last set it (None: never)
    updated_by: str | None  # their email, if their account still exists


async def switch_rows(session: AsyncSession) -> list[SwitchRow]:
    """Every server switch (server_settings), with who last set it."""
    found = await session.exec(
        select(ServerSetting, User.email).outerjoin(
            User, col(User.id) == col(ServerSetting.updated_by)
        )
    )
    stored = {row.key: (row, email) for row, email in found}
    rows = []
    for key, default in server_settings.DEFAULTS.items():
        row, email = stored.get(key, (None, None))
        value = row.value if row is not None else default
        rows.append(
            SwitchRow(
                key=key,
                description=server_settings.DESCRIPTIONS[key],
                value=shown(value),
                default=shown(default),
                changed=value != default,
                updated_at=row.updated_at if row is not None else None,
                updated_by=email,
            )
        )
    return rows


# --- Strava's API Policy without the webhook ------------------------------------------------


@dataclass(frozen=True)
class StravaPolicy:
    """How this server notices activities deleted on Strava and access revoked from Strava's
    side (Strava's API Policy: within 48 hours and 30 days), from the settings. Shown on Admin >
    Settings, and the privacy page says the same. `deletes` and `revokes` are "day" (within a
    day: the webhook, or the nightly syncs with the setting that acts on what they find),
    "sync" (only when a sync happens to run) or None (not until the user unlinks)."""

    webhook: bool
    nightly_setting: bool
    nightly_run: bool
    forget_unlisted: bool
    unlink_if_revoked: bool
    deletes: str | None
    revokes: str | None

    @property
    def met(self) -> bool:
        return self.deletes == "day" and self.revokes == "day"


def strava_policy(settings: Settings) -> StravaPolicy:
    def timing(enabled: bool) -> str | None:
        if settings.strava_webhook_enabled or (enabled and settings.nightly_syncs_run):
            return "day"
        return "sync" if enabled else None

    return StravaPolicy(
        webhook=settings.strava_webhook_enabled,
        nightly_setting=settings.strava_nightly_syncs,
        nightly_run=settings.nightly_syncs_run,
        forget_unlisted=settings.strava_forget_unlisted,
        unlink_if_revoked=settings.strava_unlink_if_revoked,
        deletes=timing(settings.strava_forget_unlisted),
        revokes=timing(settings.strava_unlink_if_revoked),
    )
