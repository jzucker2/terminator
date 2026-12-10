"""Sphinx configuration for terminator's docs site (`make docs`; published to GitHub Pages).

Pages are Markdown (MyST). The reference pages under reference/ are written from the code
before each build (_ext/generate.py) and aren't in git.
"""

import sys
from pathlib import Path

DOCS = Path(__file__).resolve().parent
ROOT = DOCS.parent
sys.path.insert(0, str(DOCS / "_ext"))  # terminator_docs

project = "terminator"
release = version = (ROOT / "VERSION").read_text().strip()
html_title = f"terminator {release}"
html_baseurl = "https://jzucker2.github.io/terminator/"

extensions = ["myst_parser", "terminator_docs"]
source_suffix = {".md": "markdown"}
exclude_patterns = ["_build", "_ext", "_extra"]
# GitHub-style anchors for headings, so links like page.md#a-heading work here and on GitHub.
myst_heading_anchors = 4

html_theme = "furo"
html_extra_path = ["_extra"]  # openapi.json, written by _ext/generate.py

# `make docs-linkcheck`: links to this repo's files are checked by a test instead (they may
# not be on master yet), and localhost ones only work on a running server.
linkcheck_ignore = [
    r"https://github\.com/jzucker2/terminator(/.*)?",
    r"https://jzucker2\.github\.io/terminator(/.*)?",
    r"https?://localhost.*",
]
linkcheck_anchors = False
