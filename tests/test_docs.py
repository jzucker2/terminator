"""The docs site: the reference pages docs/_ext/generate.py writes from the code cover all of
it (every setting with its description, job kind, route and metric), and links from the pages
to files in the repo point at files that exist. `make docs` checks the rest (links between
pages, anchors), strictly."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_metrics import mclient, metrics_app, scrape_headers  # noqa: F401 (fixtures)
from tests.test_prometheus_alerts import served_metrics

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
sys.path.insert(0, str(DOCS / "_ext"))

import generate  # noqa: E402
import terminator_docs  # noqa: E402

# What prometheus_client adds to a family's name for its samples.
SAMPLE_SUFFIXES = ("_total", "_created", "_bucket", "_count", "_sum")
REPO_LINK = re.compile(r"https://github\.com/jzucker2/terminator/(?:blob|tree)/master/([^)\s>#]+)")


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The generated pages, written as a docs build writes them (fixed settings, empty cwd)."""
    out = tmp_path_factory.mktemp("docs")
    env = {
        k: v for k, v in os.environ.items() if k in terminator_docs._PASSED_ON
    } | terminator_docs.SETTINGS
    subprocess.run(  # noqa: S603
        [sys.executable, str(DOCS / "_ext" / "generate.py"), str(out)],
        cwd=out,
        env=env,
        check=True,
        capture_output=True,
    )
    return out / "reference"


def test_every_setting_has_a_description():
    from app.core.config import Settings

    comments = generate.setting_comments(generate.CONFIG.read_text())
    for name in Settings.model_fields:
        assert name in comments, f"{name} has no comment above it in app/core/config.py"
        section, text = comments[name]
        assert text.strip(), f"{name}'s comment is empty"
        assert section, f"{name} is in no section"


def test_the_settings_page_lists_every_setting(reference: Path):
    from app.core.config import Settings

    page = (reference / "settings.md").read_text()
    for name in Settings.model_fields:
        assert f"`{name.upper()}`" in page, name


def test_the_jobs_page_lists_every_kind_and_message(reference: Path):
    from app.web.routes import MESSAGES
    from app.worker.jobs import JOB_KINDS

    page = (reference / "jobs.md").read_text()
    kinds = {kind for _source, kind in JOB_KINDS.values()}
    for kind in kinds:
        assert f"`{kind}`" in page, kind
    for code in MESSAGES:
        assert f"`{code}`" in page, code


def test_the_api_page_lists_every_route(reference: Path):
    from app.main import create_app

    page = (reference / "api.md").read_text()
    for path in create_app().openapi()["paths"]:
        assert f"`{path}`" in page, path


async def test_the_metrics_page_lists_every_metric_served(
    reference: Path,
    metrics_app,
    mclient,
    scrape_headers,
):
    page = (reference / "metrics.md").read_text()
    documented = set(re.findall(r"^\| `([a-z_:]+)` \|", page, re.MULTILINE))
    served = await served_metrics(metrics_app, mclient, scrape_headers)
    # A served name is its family's (the page's name, less `_total`) plus a suffix, or none.
    bases = {name.removesuffix("_total") for name in documented}
    families = set()
    for name in served - {n for n in served if n.startswith(("process_", "python_"))}:
        stems = [name] + [name.removesuffix(s) for s in SAMPLE_SUFFIXES if name.endswith(s)]
        families.add(next((stem for stem in stems if stem in bases), name))
    assert families - bases == set(), "served but not on the metrics page"
    assert bases - families == set(), "on the metrics page but not served"


def _pages() -> list[Path]:
    pages = [ROOT / "README.md", ROOT / "AGENTS.md"]
    pages += [p for p in DOCS.rglob("*.md") if not {"_build", "reference"} & set(p.parts)]
    return pages


def test_links_to_repo_files_point_at_files_that_exist():
    for page in _pages():
        for path in REPO_LINK.findall(page.read_text()):
            assert (ROOT / path.rstrip("/")).exists(), f"{page.name} links to missing {path}"
