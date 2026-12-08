"""The app version, read from the VERSION file at the repo root (bump it with `make bump`)."""

import re
from functools import lru_cache
from pathlib import Path

VERSION_FILE = Path(__file__).resolve().parents[2] / "VERSION"
# Plain MAJOR.MINOR.PATCH. No pre-release suffixes: Python packaging (pyproject.toml, uv)
# spells those differently from semver (1.0.0rc1 vs 1.0.0-rc.1), so the two would disagree.
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


@lru_cache
def get_version() -> str:
    try:
        return VERSION_FILE.read_text().strip()
    except FileNotFoundError:
        return "0.0.0+unknown"
