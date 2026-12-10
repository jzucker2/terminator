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
    "WEB_ENABLED": "true",
    "METRICS_ENABLED": "true",
}
_PASSED_ON = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


def generate(app: Any) -> None:
    env = {k: v for k, v in os.environ.items() if k in _PASSED_ON} | SETTINGS
    with tempfile.TemporaryDirectory() as cwd:
        subprocess.run(  # noqa: S603 (our own script, with this interpreter)
            [sys.executable, str(DOCS / "_ext" / "generate.py"), str(DOCS)],
            cwd=cwd,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
        )


def setup(app: Any) -> dict[str, Any]:
    app.connect("builder-inited", generate)
    return {"version": "1", "parallel_read_safe": True, "parallel_write_safe": True}
