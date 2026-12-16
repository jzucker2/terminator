"""The image always gets Debian's current security fixes (see the Dockerfile's comment above
APT_REFRESH, and docs/development.md).

Its `apt-get upgrade` step must never come from the build cache: a cached one keeps the
packages of the day it was first built, so rebuilding a release ships the same vulnerable ones
again (0.57.0's image did, with CVE-2026-150246). A new APT_REFRESH on each build changes the
step's cache key, so these check that the step uses it and that every build that's scanned or
published passes it.
"""

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.no_database

ROOT = Path(__file__).resolve().parent.parent
WHY = "so Debian's fixes never come from the build cache (see the comment in the Dockerfile)"


def _runtime_stage() -> str:
    dockerfile = (ROOT / "Dockerfile").read_text()
    return dockerfile[dockerfile.index(" AS runtime") :]


def test_the_upgrade_step_uses_apt_refresh() -> None:
    runtime = _runtime_stage()
    assert re.search(r"^ARG APT_REFRESH\b", runtime, re.M), f"declare ARG APT_REFRESH {WHY}"
    # The RUN holding apt-get upgrade, continuation lines included.
    step = re.search(r"^RUN (?:.*\\\n)*?.*apt-get upgrade.*(?:\\\n.*)*", runtime, re.M)
    assert step is not None, "the runtime stage must run apt-get upgrade"
    assert "${APT_REFRESH" in step.group(0), f"the apt-get upgrade step must use APT_REFRESH {WHY}"
    assert runtime.index("ARG APT_REFRESH") < step.start(), "declare APT_REFRESH before the step"


def test_the_published_image_passes_a_new_apt_refresh() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
    [build] = [s for s in workflow["jobs"]["build"]["steps"] if s.get("id") == "build"]
    args = dict(
        line.split("=", 1) for line in build["with"]["build-args"].splitlines() if line.strip()
    )
    assert "APT_REFRESH" in args, f"docker.yml must pass APT_REFRESH {WHY}"
    # The build's own time: new each run, never a fixed value.
    assert args["APT_REFRESH"] == "${{ steps.info.outputs.date }}"


def test_make_image_scan_passes_a_new_apt_refresh() -> None:
    makefile = (ROOT / "Makefile").read_text()
    target = makefile[makefile.index("\nimage-scan:") :].split("\n\n", 1)[0]
    assert re.search(r'--build-arg APT_REFRESH="\$\$\(date [^)]*\)"', target), (
        f"make image-scan must build with a new APT_REFRESH {WHY}"
    )
