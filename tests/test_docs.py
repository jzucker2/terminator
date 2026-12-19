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


def test_the_commands_page_lists_every_subcommand_and_option(reference: Path):
    page = (reference / "commands.md").read_text()
    for module, _about, server in generate.COMMANDS:
        assert f"## {module}\n" in page and server in page, module
        parser = generate._parser(module)
        for name, _help, sub in generate._subcommands(parser) or [("", "", parser)]:
            if name:
                assert f"### {name}\n" in page, (module, name)
            for action in sub._actions:
                for option in action.option_strings:
                    if option not in ("-h", "--help"):
                        assert f"`{option}" in page, (module, name, option)
                if not action.option_strings and action.dest != "cmd":
                    assert f"`{action.dest}`" in page, (module, name, action.dest)


def test_the_commands_page_lists_every_make_target_that_runs_one(reference: Path):
    page = (reference / "commands.md").read_text()
    modules = "|".join(re.escape(m) for m, _, _ in generate.COMMANDS)
    target = None
    found = set()
    for line in (ROOT / "Makefile").read_text().splitlines():
        if match := re.match(r"^([\w.-]+):.*##", line):
            target = match[1]
        elif not line.startswith("\t"):
            target = None
        elif target and re.search(rf"python -m ({modules})\b", line):
            found.add(target)
    assert {"token", "superuser", "webhook-token", "strava-subscribe"} <= found
    for name in found:
        assert f"`make {name}" in page, name
    assert "`make env`" in page  # runs app.envgen through its prerequisite, .env


def test_the_commands_page_names_each_google_cloud_script_for_them(reference: Path):
    """Commands can't be run directly on Cloud Run: the page says which scripts do them."""
    page = (reference / "commands.md").read_text()
    modules = [module for module, _, _ in generate.COMMANDS]
    scripts = [
        path.relative_to(ROOT).as_posix()
        for path in sorted((ROOT / "scripts" / "gcp").glob("*.sh"))
        if path.name != "lib.sh"  # sourced by the others (superuser.sh, ...), never run
        and any(module in path.read_text() for module in modules)
    ]
    assert scripts
    for script in scripts:
        assert f"`{script}`" in page, script


def test_every_command_line_is_on_the_commands_page():
    listed = {module for module, _, _ in generate.COMMANDS}
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text()
        if '__name__ == "__main__"' in text and "def parser(" in text:
            module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
            assert module in listed, f"{module}: add it to generate.COMMANDS"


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


def test_server_psql_uses_the_databases_own_names(tmp_path: Path):
    """`docker compose exec db sh -c '...'` runs in the db container, whose POSTGRES_USER and
    POSTGRES_DB are the stack's (from .env, `app` by default): the command must use those,
    not fixed names. Run each such example as the container would, with a psql that echoes."""
    import os
    import subprocess

    import yaml

    compose = yaml.safe_load((DOCS / "deploy" / "compose.yaml").read_text())
    assert {"POSTGRES_USER", "POSTGRES_DB"} <= set(compose["services"]["db"]["environment"])

    for page in _pages():
        assert "docker compose exec db psql" not in page.read_text(), f"{page}: fixed names"

    psql = tmp_path / "psql"
    psql.write_text('#!/bin/sh\necho "$@"\n')
    psql.chmod(0o755)
    scripts = [
        script
        for page in _pages()
        for script in re.findall(r"docker compose exec db sh -c '([^']*)'", page.read_text())
    ]
    assert scripts, "no server psql example found"
    for script in scripts:
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "POSTGRES_USER": "u1",
            "POSTGRES_DB": "d1",
        }
        done = subprocess.run(  # noqa: S603 (an example from our own docs)
            ["/bin/sh", "-c", script], env=env, capture_output=True, text=True, check=True
        )
        assert done.stdout.split() == ["-U", "u1", "d1"], script


def test_shell_examples_have_no_make_escaped_dollars():
    """`$$` is how a Makefile writes `$`; typed into a shell it's the shell's process id."""
    for page in _pages():
        assert "$$" not in page.read_text(), page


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


def test_the_link_check_skips_only_this_repo_and_its_site() -> None:
    """`linkcheck_ignore` patterns match from a link's start: unanchored, the server's would skip
    the iOS app's repo and site (`terminator-iOS`) too, which the docs link and CI should check."""
    import runpy

    ignored = runpy.run_path(str(ROOT / "docs" / "conf.py"))["linkcheck_ignore"]
    skipped = {
        "https://github.com/jzucker2/terminator": True,
        "https://github.com/jzucker2/terminator/blob/master/AGENTS.md": True,
        "https://jzucker2.github.io/terminator/api.html": True,
        "http://localhost:8847/docs": True,
        "https://github.com/jzucker2/terminator-iOS": False,
        "https://github.com/jzucker2/terminator-iOS/pull/61": False,
        "https://jzucker2.github.io/terminator-iOS/getting-started.html": False,
    }
    for link, expected in skipped.items():
        assert any(re.match(pattern, link) for pattern in ignored) is expected, link


def test_the_roadmap_is_planned_then_done_newest_first():
    """AGENTS.md: Planned (open items, by area), then Done (shipped, newest release first)."""
    text = (ROOT / "docs" / "roadmap.md").read_text()
    planned, done = text.split("\n## Planned\n")[1].split("\n## Done\n")
    assert "- [x]" not in planned and "- [ ]" not in done
    assert planned.count("- [ ]") > 0 and planned.lstrip().startswith("### ")
    assert "still open" not in done.lower()
    items = re.findall(r"^- \[x\] \*\*.+?\*\* \((\d+)\.(\d+)\.(\d+)", done, re.M)
    assert len(items) == done.count("\n- [x]") + done.startswith("- [x]")  # each has a release
    versions = [tuple(map(int, v)) for v in items]
    assert versions == sorted(versions, reverse=True)
