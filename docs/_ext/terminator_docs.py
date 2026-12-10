"""Sphinx extension: write the reference pages from the code (generate.py) before each build.

generate.py runs in a subprocess, started in an empty folder with only these settings (and
PATH and the like) in its environment, so a local `.env` or the shell's settings can't change
what the docs say: the API reference, for example, always includes the Strava webhook routes.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DOCS = Path(__file__).resolve().parent.parent
# Required settings need a value to import the app; none of these end up in the docs.
SETTINGS = {
    "SECRET_KEY": "docs",
    "TOKEN_ENCRYPTION_KEY": "docs",
    "STRAVA_CLIENT_ID": "1",
    "STRAVA_CLIENT_SECRET": "docs",
    # Document every route, whatever a server turns on.
    "STRAVA_WEBHOOK_ENABLED": "true",
    "STRAVA_WEBHOOK_VERIFY_TOKEN": "docs-placeholder-token",
    "WEB_ENABLED": "true",
    "METRICS_ENABLED": "true",
}
_PASSED_ON = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


def generator_env() -> dict[str, str]:
    """The generator's whole environment: PATH and the like, and SETTINGS; nothing else."""
    return {k: v for k, v in os.environ.items() if k in _PASSED_ON} | SETTINGS


def run_generator(out: Path) -> None:
    """Write the reference pages into `out`, from nothing of this machine's but the code: none
    of its settings (environment or `.env`) can end up in the docs. tests/test_docs.py checks."""
    with tempfile.TemporaryDirectory() as cwd:
        subprocess.run(  # noqa: S603 (our own script, with this interpreter)
            [sys.executable, str(DOCS / "_ext" / "generate.py"), str(out)],
            cwd=cwd,
            env=generator_env(),
            check=True,
            stdout=subprocess.DEVNULL,
        )


def generate(app: Any, config: Any = None) -> None:
    run_generator(DOCS)


def setup(app: Any) -> dict[str, Any]:
    # As soon as the config is read, before Sphinx checks html_extra_path (priority 800),
    # which needs _extra/ to exist: in a fresh checkout it doesn't until this runs.
    app.connect("config-inited", generate, priority=100)
    return {"version": "1", "parallel_read_safe": True, "parallel_write_safe": True}
