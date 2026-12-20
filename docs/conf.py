"""Sphinx configuration for terminator's docs site (`make docs`; published to GitHub Pages).

Pages are Markdown (MyST). The reference pages under reference/ are written from the code
before each build (_ext/generate.py) and aren't in git.
"""

import html
import os
import sys
from pathlib import Path

DOCS = Path(__file__).resolve().parent
ROOT = DOCS.parent
sys.path.insert(0, str(DOCS / "_ext"))  # terminator_docs

SITE = "https://jzucker2.github.io/terminator/"

project = "terminator"
copyright = "2026 Jordan Zucker (MIT License)"
release = version = (ROOT / "VERSION").read_text().strip()
html_title = f"terminator {release}"
html_baseurl = SITE

# A preview of unreleased docs (DOCS_PREVIEW=<branch>): CI's docs artifact, and /preview/ on
# the site when the Docs workflow is given a branch. A banner says so, and links the release.
PREVIEW = os.environ.get("DOCS_PREVIEW", "").strip()
html_theme_options: dict[str, str] = {}
if PREVIEW:
    html_title = f"terminator preview ({PREVIEW})"
    html_baseurl = f"{SITE}preview/"
    html_theme_options["announcement"] = (
        f"Preview of <code>{html.escape(PREVIEW)}</code>: not released yet. "
        f'<a href="{SITE}">Docs for the latest release</a>'
    )

extensions = ["myst_parser", "terminator_docs"]
source_suffix = {".md": "markdown"}
exclude_patterns = ["_build", "_ext", "_extra"]
# GitHub-style anchors for headings, so links like page.md#a-heading work here and on GitHub.
myst_heading_anchors = 4

html_theme = "furo"
# The web GUI's robot, on a page with a blue eye: _static/favicon.svg.
html_favicon = "_static/favicon.svg"
html_extra_path = ["_extra"]  # openapi.json, written by _ext/generate.py

# `make docs-linkcheck`: links to this repo's files are checked by a test instead (they may
# not be on master yet), and localhost ones only work on a running server. Each pattern is
# matched from the start of a link, so the first two end at `$`: unanchored, they'd match the
# iOS app's repo and site too (`terminator-iOS`), which are checked.
linkcheck_ignore = [
    r"https://github\.com/jzucker2/terminator(/.*)?$",
    r"https://jzucker2\.github\.io/terminator(/.*)?$",
    r"https?://localhost.*",
]
linkcheck_anchors = False
