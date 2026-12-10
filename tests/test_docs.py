"""The docs site: the reference pages docs/_ext/generate.py writes from the code cover all of
it (every setting with its description, job kind, route and metric), and links from the pages
to files in the repo point at files that exist. `make docs` checks the rest (links between
pages, anchors), strictly."""

import re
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


# Settings as this machine might have them: none of these may reach the docs.
LOCAL = {
    "SECRET_KEY": "local-secret-key-sentinel",
    "STRAVA_CLIENT_SECRET": "local-strava-secret-sentinel",
    "DATABASE_URL": "postgresql+psycopg://me:local-db-sentinel@db.internal/app",
    "AIRNOW_API_KEY": "local-airnow-sentinel",
    "NWS_USER_AGENT": "(terminator, local-contact-sentinel@example.com)",
    "REPO_URL": "https://local-repo-sentinel.example.com",
}


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Everything the generator writes, as a docs build runs it, on a machine with LOCAL set."""
    out = tmp_path_factory.mktemp("docs")
    with pytest.MonkeyPatch.context() as mp:
        for name, value in LOCAL.items():
            mp.setenv(name, value)
        terminator_docs.run_generator(out)
    return out


@pytest.fixture(scope="module")
def reference(generated: Path) -> Path:
    return generated / "reference"


def test_the_generator_gets_none_of_this_machines_settings(monkeypatch: pytest.MonkeyPatch):
    for name, value in LOCAL.items():
        monkeypatch.setenv(name, value)
    env = terminator_docs.generator_env()
    assert not set(LOCAL.values()) & set(env.values())
    assert set(env) <= set(terminator_docs._PASSED_ON) | set(terminator_docs.SETTINGS)


def test_the_generated_docs_hold_nothing_of_this_machine(generated: Path):
    """Not its settings (the generator runs with fixed ones), nor its paths."""
    local = [*LOCAL.values(), str(ROOT), str(Path.home())]
    files = [p for p in generated.rglob("*") if p.is_file()]
    assert files
    for path in files:
        text = path.read_text()
        found = [value for value in local if value in text]
        assert not found, f"{path.name} holds {found}"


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


def test_a_preview_build_says_so_and_escapes_the_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    import runpy

    monkeypatch.setenv("DOCS_PREVIEW", "x<script>")
    conf = runpy.run_path(str(ROOT / "docs" / "conf.py"))
    banner = conf["html_theme_options"]["announcement"]
    assert "x&lt;script&gt;" in banner and "<script>" not in banner
    assert conf["html_baseurl"].endswith("/preview/")

    monkeypatch.delenv("DOCS_PREVIEW")
    released = runpy.run_path(str(ROOT / "docs" / "conf.py"))
    assert "announcement" not in released["html_theme_options"]
