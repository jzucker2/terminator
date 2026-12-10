"""Write the docs site's reference pages from the code, so they can't drift from it.

    python docs/_ext/generate.py <out dir>

Writes into <out dir>: reference/api.md and openapi.json (FastAPI's schema),
reference/settings.md (`Settings`, with the comments above each field), reference/metrics.md
(every metric /metrics serves), reference/jobs.md (job kinds, their titles, retries and
limits) and reference/code.md (each module's docstrings).

The Sphinx extension next to this file runs it before each build, in a subprocess started in
an empty folder with fixed settings, so a local `.env` can't change what the docs say.
"""

import ast
import inspect
import json
import pkgutil
import re
import shutil
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "app" / "core" / "config.py"
GENERATED = (
    "```{note}\nThis page is generated from the code each time the docs are built "
    "(`docs/_ext/generate.py`), so it always matches this release. Don't edit it.\n```\n"
)
# The packages whose modules are documented from their docstrings (reference/code.md).
CODE_PACKAGES = ("app.core", "app.services", "app.worker")


def _cell(text: object) -> str:
    """Text safe inside a Markdown table cell."""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _table(header: Iterable[str], rows: Iterable[Iterable[object]]) -> str:
    head = list(header)
    lines = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines) + "\n"


# -- Settings ---------------------------------------------------------------------------


def setting_comments(source: str) -> dict[str, tuple[str, str]]:
    """Each Settings field's (section, description), from config.py's comments: the comment
    block right above a field describes it (a field right below another, with no comment of
    its own, shares that one); a one- or two-word comment line on its own starts a section."""
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    lines = source.splitlines()
    found: dict[str, tuple[str, str]] = {}
    section, previous_line, previous_text = "General", -2, ""
    for node in cls.body:
        if not (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
            continue
        line = node.lineno - 1
        block: list[str] = []
        i = line - 1
        while i >= 0 and lines[i].strip().startswith("#"):
            block.insert(0, lines[i].strip().lstrip("#").strip())
            i -= 1
        if block and re.fullmatch(r"[A-Z][\w-]*( [\w-]+)?", block[0]):
            section = block.pop(0)
        if block:
            text = " ".join(block)
        elif previous_line == line - 1:
            text = previous_text  # shares the comment of the field just above
        else:
            text = ""
        found[node.target.id] = (section, text)
        previous_line, previous_text = node.end_lineno - 1 if node.end_lineno else line, text
    return found


def _default(field: Any) -> str:
    from pydantic import SecretStr
    from pydantic_core import PydanticUndefined

    if field.default is PydanticUndefined and field.default_factory is None:
        return "required"
    value = field.get_default(call_default_factory=True)
    if value is None:
        return "unset"
    if isinstance(value, SecretStr):
        return "(secret)"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, list):
        return json.dumps(value)
    return str(value)


def _type(annotation: Any) -> str:
    text = getattr(annotation, "__name__", None) or str(annotation)
    text = str(annotation) if "[" in str(annotation) or "|" in str(annotation) else text
    text = re.sub(r"\b(typing|pydantic\.types|zoneinfo|stravalib\.protocol)\.", "", text)
    return text.replace("<class '", "").replace("'>", "").replace("NoneType", "None")


def settings_page() -> str:
    from app.core.config import Settings

    comments = setting_comments(CONFIG.read_text())
    sections: dict[str, list[tuple[str, str, str, str]]] = {}
    for name, field in Settings.model_fields.items():
        section, text = comments.get(name, ("General", ""))
        sections.setdefault(section, []).append(
            (f"`{name.upper()}`", f"`{_type(field.annotation)}`", f"`{_default(field)}`", text)
        )
    out = [
        "# Settings",
        "",
        GENERATED,
        "Every setting is an environment variable (in development, `.env` works too). The "
        "examples to start from are `.env.example` (development) and `docs/deploy/env.example` "
        "(servers, made by `python -m app.envgen`). `required` settings have no default.",
        "",
    ]
    for section, rows in sections.items():
        out += [f"## {section}", "", _table(("Setting", "Type", "Default", "What it does"), rows)]
    return "\n".join(out)


# -- API --------------------------------------------------------------------------------


def openapi() -> dict[str, Any]:
    from app.main import create_app

    schema: dict[str, Any] = create_app().openapi()
    return schema


def api_page(schema: dict[str, Any]) -> str:
    by_tag: dict[str, list[tuple[str, str, str]]] = {}
    for path, operations in sorted(schema.get("paths", {}).items()):
        for method, op in operations.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            tag = (op.get("tags") or ["other"])[0]
            summary = op.get("summary") or ""
            first = (op.get("description") or "").strip().split("\n\n")[0]
            by_tag.setdefault(tag, []).append(
                (
                    f"`{method.upper()}`",
                    f"`{path}`",
                    f"**{summary}**. {first}" if first else summary,
                )
            )
    out = [
        "# API",
        "",
        GENERATED,
        f"Version {schema['info']['version']}. Every route is under the server's address; "
        "most need a login token (`Authorization: Bearer ...`, see "
        "[Using the API](../api.md)). The full schema, with every parameter and response, is "
        "{download}`openapi.json <../_extra/openapi.json>` (also at `/openapi.json` on this "
        "site): load it into any OpenAPI viewer, or open `/docs` on a running server for the "
        "interactive version.",
        "",
    ]
    for tag in sorted(by_tag):
        out += [f"## {tag}", "", _table(("Method", "Path", "What it does"), by_tag[tag])]
    return "\n".join(out)


# -- Metrics ----------------------------------------------------------------------------


def metric_rows() -> Iterator[tuple[str, str, str, str, str]]:
    """(name, type, labels, where it's counted, help) for every metric /metrics serves."""
    import fakeredis
    from prometheus_client.metrics import MetricWrapperBase

    from app.core import counters
    from app.core.metrics import Metrics, RedisCollector, RedisReading
    from app.core.version import get_version
    from app.services.strava_metrics import RateLimit
    from app.worker import followups

    suffix = {"counter": "_total", "histogram": "", "gauge": "", "info": "_info"}
    where = "API, as it happens or at each scrape"
    metrics = Metrics(get_version())
    seen = set()
    # The ones Metrics keeps (labels even before anything's counted), then anything else on its
    # registry (such as the build info), less prometheus_client's own process_* and python_*.
    for value in vars(metrics).values():
        if isinstance(value, MetricWrapperBase):
            kind = value._type
            seen.add(value._name)
            name = value._name.removesuffix("_total") + suffix.get(kind, "")
            labels = ", ".join(value._labelnames)
            yield name, kind, labels, where, value._documentation
    for family in metrics.registry.collect():
        if family.name in seen or family.name.startswith(("process_", "python_")):
            continue
        labels = ", ".join(sorted({k for s in family.samples for k in s.labels}))
        name = family.name + suffix.get(family.type, "")
        yield name, family.type, labels, where, family.documentation
    redis = fakeredis.FakeRedis()
    collector = RedisCollector()
    collector.reading = RedisReading(
        counters.read(redis), followups.details_state(redis), [RateLimit("all", "15m", 0, 0)]
    )
    for family in collector.collect():
        labels = sorted({k for s in family.samples for k in s.labels})
        if "component" in labels:
            labels.remove("component")
            labels.insert(0, "component")
        name = family.name + ("_total" if family.type == "counter" else "")
        where = (
            "Redis, counted by the API or the worker"
            if family.type == "counter"
            else "Redis, read at each scrape"
        )
        yield name, family.type, ", ".join(labels), where, family.documentation


def metrics_page() -> str:
    rows = sorted(metric_rows())
    return "\n".join(
        [
            "# Metrics",
            "",
            GENERATED,
            "Every metric `GET /metrics` serves, besides prometheus_client's own `process_*` "
            "and `python_*`. How to scrape them and what they mean in practice is in "
            "[Metrics](../metrics.md); suggested alerts and a Grafana dashboard are in "
            "[Prometheus](../prometheus/index.md).",
            "",
            _table(
                ("Metric", "Type", "Labels", "Kept in", "Help"),
                ((f"`{n}`", t, f"`{lab}`" if lab else "", w, h) for n, t, lab, w, h in rows),
            ),
        ]
    )


# -- Jobs -------------------------------------------------------------------------------


def _retry(value: Any) -> str:
    intervals = value.intervals if isinstance(value.intervals, list) else [value.intervals]
    return f"{value.max} retries, after " + ", ".join(f"{s} s" for s in intervals)


def jobs_page() -> str:
    from app.core.config import Settings
    from app.web.routes import JOB_TITLES, MESSAGES
    from app.worker import followups, jobs

    titles = JOB_TITLES
    rows = []
    for func, (source, kind) in jobs.JOB_KINDS.items():
        title, what = titles.get(kind, ("", ""))
        rows.append((f"`{kind}`", f"`{source}`", title, what, f"`{func}`"))
    retries = [
        (f"`{module.__name__}.{name}`", _retry(value))
        for module in (jobs, followups)
        for name, value in vars(module).items()
        if name.isupper() and type(value).__name__ == "Retry"
    ]
    limits = [
        (f"`followups.{name}`", f"`{getattr(followups, name)}`")
        for name in ("DETAILS_PAUSE_S", "BACKFILL_MAX", "BACKFILL_PAGE")
    ]
    defaults = Settings.model_fields
    settings_rows = [
        (f"`{n.upper()}`", f"`{_default(defaults[n])}`")
        for n in ("strava_sync_concurrency", "strava_details_per_day", "job_result_ttl_s")
    ]
    messages = sorted((f"`{code}`", kind, text) for code, (kind, text) in MESSAGES.items())
    return "\n".join(
        [
            "# Jobs",
            "",
            GENERATED,
            "The kinds of background job (as `GET /jobs` and Admin > Jobs report them), how "
            "they retry, and the limits on them. How they run, and what happens when "
            "something fails, is in [Jobs](../jobs.md).",
            "",
            "## Kinds",
            "",
            _table(("Kind", "Source", "Title", "What it does", "Function"), rows),
            "## Retries",
            "",
            _table(("Retry", "Schedule"), retries),
            "## Limits",
            "",
            _table(("Constant", "Value"), limits),
            "Settings that limit jobs (see [Settings](settings.md)):",
            "",
            _table(("Setting", "Default"), settings_rows),
            "## Messages",
            "",
            "The codes the web GUI's pages take as `?msg=` after an action, and what they show.",
            "",
            _table(("Code", "Kind", "Text"), messages),
        ]
    )


# -- Code -------------------------------------------------------------------------------


def code_modules() -> list[str]:
    """Every module of CODE_PACKAGES, in order."""
    import importlib

    names: list[str] = []
    for package in CODE_PACKAGES:
        pkg = importlib.import_module(package)
        names += [
            m.name
            for m in pkgutil.iter_modules(pkg.__path__, prefix=f"{package}.")
            if not m.name.endswith("__main__")
        ]
    return names


def _members(module: Any) -> list[tuple[str, Any]]:
    """A module's own public functions and classes (not what it imports), in source order."""
    own = [
        (name, obj)
        for name, obj in vars(module).items()
        if not name.startswith("_")
        and (inspect.isfunction(obj) or inspect.isclass(obj))
        and getattr(obj, "__module__", None) == module.__name__
    ]

    def line(item: tuple[str, Any]) -> int:
        try:
            return inspect.getsourcelines(item[1])[1]
        except (OSError, TypeError):
            return 0

    return sorted(own, key=line)


def _signature(obj: Any) -> str:
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return "(...)"


def code_page() -> str:
    import importlib

    out = [
        "# Code",
        "",
        GENERATED,
        "The app's modules, from their docstrings: what each holds, and its own public "
        "functions and classes. The conventions they follow are in "
        "[AGENTS.md](https://github.com/jzucker2/terminator/blob/master/AGENTS.md).",
        "",
    ]
    for name in code_modules():
        module = importlib.import_module(name)
        out += [f"## `{name}`", "", inspect.getdoc(module) or "", ""]
        for member, obj in _members(module):
            kind = "class" if inspect.isclass(obj) else "def"
            signature = "" if inspect.isclass(obj) else _signature(obj)
            out += [
                f"### `{member}`",
                "",
                "```python",
                f"{kind} {member}{signature}",
                "```",
                "",
                inspect.getdoc(obj) or "",
                "",
            ]
    return "\n".join(out)


# -- Main -------------------------------------------------------------------------------


def write(out: Path) -> list[Path]:
    reference, extra = out / "reference", out / "_extra"
    # Both hold only what this writes (and are gitignored): start them empty, so a page it no
    # longer writes can't linger and fail the strict build as a page in no toctree.
    for folder in (reference, extra):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
    schema = openapi()
    pages = {
        "api.md": api_page(schema),
        "settings.md": settings_page(),
        "metrics.md": metrics_page(),
        "jobs.md": jobs_page(),
        "code.md": code_page(),
    }
    written = []
    for name, text in pages.items():
        path = reference / name
        path.write_text(text)
        written.append(path)
    (extra / "openapi.json").write_text(json.dumps(schema, indent=2) + "\n")
    return written


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    for path in write(Path(sys.argv[1])):
        print(path)
