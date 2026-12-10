"""Print settings from an env example with fresh secrets: as JSON (default) or as a .env file.

    python -m app.envgen [--from FILE] [--format json|env] > settings.json

Reads an env example (default: docs/deploy/env.example, also in the image), fills in secrets
that are empty or `change-me`, and sets TERMINATOR_VERSION (if it has one) to this release.
Everything else stays as the example has it, so fill in the Strava values afterwards.

- `json`: the uncommented settings, in order, for a server where they go somewhere other than
  a .env file (a container platform's environment form, a secrets manager).
- `env`: the example itself with those values filled in, comments and all (`make .env`).

Standard library only (no settings are loaded), so it runs before any secret exists:

    docker run --rm ghcr.io/jzucker2/terminator:<version> python -m app.envgen

`--secret NAME` prints only a fresh value for one of them, for a .env that already exists
(a setting added since, or one to replace):

    python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN
"""

import argparse
import base64
import json
import os
import re
import secrets
import sys
from collections.abc import Callable
from pathlib import Path

from app.core.version import get_version

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "docs" / "deploy" / "env.example"
PLACEHOLDERS = {"", "change-me"}
LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


def _fernet_key() -> str:
    # The format cryptography's Fernet.generate_key() returns: 32 random bytes, url-safe base64.
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


# Generated when the example leaves them empty or as a placeholder. Hex keeps the password
# safe inside DATABASE_URL, which compose builds from it.
SECRETS: dict[str, Callable[[], str]] = {
    "SECRET_KEY": lambda: secrets.token_hex(32),
    "TOKEN_ENCRYPTION_KEY": _fernet_key,
    "POSTGRES_PASSWORD": lambda: secrets.token_hex(24),
    "STRAVA_WEBHOOK_VERIFY_TOKEN": lambda: secrets.token_hex(16),
}


def parse(text: str) -> dict[str, str]:
    """The uncommented KEY=value settings, in order. Surrounding quotes are dropped."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        match = LINE.match(raw.strip())
        if match:
            key, value = match.group(1), match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
    return values


def generate(text: str) -> dict[str, str]:
    values = parse(text)
    for key, make in SECRETS.items():
        if key in values and values[key] in PLACEHOLDERS:
            values[key] = make()
    if "TERMINATOR_VERSION" in values:
        values["TERMINATOR_VERSION"] = get_version()
    return values


def render(text: str, values: dict[str, str], fmt: str) -> str:
    """`values` (from `generate(text)`) as JSON, or as `text` with the line of each setting
    whose value changed rewritten (every other line kept as written, comments included)."""
    if fmt == "json":
        return json.dumps(values, indent=2) + "\n"
    original = parse(text)
    lines = []
    for raw in text.splitlines():
        match = LINE.match(raw.strip())
        key = match.group(1) if match else None
        if key is not None and values[key] != original[key]:
            raw = f"{key}={values[key]}"
        lines.append(raw)
    return "\n".join(lines) + "\n"


def parser() -> argparse.ArgumentParser:
    """The command line (the docs' Commands page is written from it)."""
    parser = argparse.ArgumentParser(
        prog="python -m app.envgen", description=__doc__.split("\n\n")[0] if __doc__ else None
    )
    parser.add_argument(
        "--from",
        dest="source",
        type=Path,
        default=DEFAULT_SOURCE,
        help="env example to start from (default: docs/deploy/env.example)",
    )
    parser.add_argument(
        "--format",
        choices=("json", "env"),
        default="json",
        help="json: the settings as a JSON object (default); env: a .env file, comments and all",
    )
    parser.add_argument(
        "--secret",
        choices=sorted(SECRETS),
        help="print only a fresh value for this setting, and nothing else",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.secret:
        print(SECRETS[args.secret]())
        return 0
    try:
        text = args.source.read_text()
    except OSError as exc:
        print(f"error: can't read {args.source}: {exc.strerror}", file=sys.stderr)
        return 1
    sys.stdout.write(render(text, generate(text), args.format))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
