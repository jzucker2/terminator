"""Write the docs site's reference pages from the code, so they can't drift from it.

    python docs/_ext/generate.py <out dir>

Writes into <out dir>: reference/api.md and openapi.json (FastAPI's schema),
reference/settings.md (`Settings`, with the comments above each field), reference/metrics.md
(every metric /metrics serves), reference/jobs.md (job kinds, their titles, retries and
limits), reference/commands.md (each command line's subcommands and options, from its argparse
parser, with the Makefile targets that run them) and reference/code.md (each module's
docstrings).

The Sphinx extension next to this file runs it before each build, in a subprocess started in
an empty folder with fixed settings, so a local `.env` can't change what the docs say.
"""

import argparse
import ast
import importlib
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
MAKEFILE = ROOT / "Makefile"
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


# -- Commands ---------------------------------------------------------------------------

# The command lines, each a module with a `parser()`: (module, what it's for, how a server
# running the published image runs it).
COMMANDS = (
    (
        "app.cli",
        "Accounts, superusers, login tokens and API keys.",
        "docker compose exec api python -m app.cli",
    ),
    (
        "app.envgen",
        "Settings with fresh secrets, for a new server or one setting a `.env` lacks. It reads "
        "no settings, so it runs whether the stack is up or not (before any `.env`: "
        "`docker run --rm ghcr.io/jzucker2/terminator:<version> python -m app.envgen`).",
        "docker compose run --rm --no-deps api python -m app.envgen",
    ),
    (
        "app.strava_webhook_cli",
        "The Strava app's webhook subscription ([Strava webhook](../strava-webhook.md)).",
        "docker compose exec api python -m app.strava_webhook_cli",
    ),
)
_TARGET = re.compile(r"^([A-Za-z.][\w.-]*):([^=#]*?)(?:##\s*(.*))?$")
_RUNS = re.compile(r"python -m (app\.\w+)(?: ([a-z][a-z-]*))?")
_VARIABLE = re.compile(r"\$\(([a-z]\w*)\)")  # make's own and the Makefile's are upper case
_REQUIRED = re.compile(r'-n "\$\(([a-z]\w*)\)"')  # test -n "$(email)" [-a -n "$(name)"]


class Target:
    """A Makefile target: what its recipe runs, and the variables it takes."""

    def __init__(self, name: str, deps: list[str], documented: bool) -> None:
        self.name, self.deps, self.documented = name, deps, documented
        self.recipe: list[str] = []
        self.ran: set[tuple[str, str | None]] = set()

    def runs(self, targets: dict[str, "Target"]) -> set[tuple[str, str | None]]:
        """(module, subcommand) pairs it runs; a target without a recipe runs its
        prerequisites'."""
        found = {(m, s or None) for line in self.recipe for m, s in _RUNS.findall(line)}
        if not self.recipe:
            for dep in self.deps:
                if dep in targets:
                    found |= targets[dep].runs(targets)
        return found

    def usage(self) -> str:
        text = " ".join(self.recipe)
        required = _REQUIRED.findall(text)
        names = list(dict.fromkeys(_VARIABLE.findall(text)))
        names.sort(key=lambda n: n not in required)
        args = [f"{n}=…" if n in required else f"[{n}=…]" for n in names]
        return " ".join(["make", self.name, *args])


def make_targets(makefile: str) -> list[Target]:
    """The documented targets (`## help`) that run one of the commands."""
    targets: dict[str, Target] = {}
    current = None
    for line in makefile.splitlines():
        if line.startswith("\t") and current is not None:
            current.recipe.append(line)
        elif (match := _TARGET.match(line)) and match[1] != ".PHONY":
            current = targets[match[1]] = Target(match[1], match[2].split(), bool(match[3]))
        elif line.strip():
            current = None
    for target in targets.values():
        target.ran = target.runs(targets)
    return [t for t in targets.values() if t.documented and t.ran]


def _one_line(prog: str) -> argparse.HelpFormatter:
    # A fixed width, so usage lines don't depend on the terminal the docs are built in.
    return argparse.HelpFormatter(prog, width=1000)


def _parser(module: str) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = importlib.import_module(module).parser()
    parser.formatter_class = _one_line
    return parser


def _subcommands(parser: argparse.ArgumentParser) -> list[tuple[str, str, Any]]:
    """(name, help, parser) of each subcommand, in order; none for a command without them."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            helps = {a.dest: a.help or "" for a in action._choices_actions}
            for sub in action.choices.values():
                sub.formatter_class = _one_line
            return [(name, helps.get(name, ""), p) for name, p in action.choices.items()]
    return []


def _options(parser: argparse.ArgumentParser) -> list[tuple[str, str]]:
    rows = []
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction | argparse._SubParsersAction):
            continue
        value = f" {action.metavar or action.dest.upper()}" if action.nargs != 0 else ""
        name = ", ".join(f"`{o}{value}`" for o in action.option_strings)
        name = name or f"`{action.metavar or action.dest}`"
        text = action.help or ""
        if action.choices is not None:
            text += (
                ("; " if text else "")
                + "one of "
                + ", ".join(f"`{getattr(c, 'value', c)}`" for c in action.choices)
            )
        if action.required and action.option_strings:
            text += " (required)"
        rows.append((name, text))
    return rows


def _usage(parser: argparse.ArgumentParser) -> str:
    usage = parser.format_usage().removeprefix("usage: ").strip()
    return re.sub(r" \[-h\]", "", usage)


def commands_page() -> str:
    makefile = make_targets(MAKEFILE.read_text())
    out = [
        "# Commands\n",
        GENERATED,
        "Admin commands run inside the app's image, with its settings. On a server running the "
        "published image with the compose stack ([Deploying](../deploy/index.md)), run each "
        "as its section shows, from the folder with `compose.yaml` (add `-T` after `exec` to "
        "capture what it prints: `TOKEN=$(docker compose exec -T api python -m app.cli token "
        "me@example.com)`). In development, the `make` targets listed with each run it in the "
        "stack for you. On Google Cloud ([Hosting on Google Cloud](../deploy/google-cloud.md)), "
        "`scripts/gcp/superuser.sh` runs `create-user --superuser` (a new superuser account) "
        "and `scripts/gcp/strava-webhook.sh` does the webhook's subscription; there's no "
        "script for the other commands, and API keys, accounts and invites are in the GUI "
        "(Settings, Admin).\n",
    ]
    for module, about, server in COMMANDS:
        parser = _parser(module)
        out += [f"## {module}\n", about + "\n", f"On a server: `{server} ...`\n"]
        subs = _subcommands(parser) or [("", parser.description or "", parser)]
        for name, help_, sub in subs:
            if name:
                out.append(f"### {name}\n")
            if help_ and name:
                out.append(help_.rstrip(".") + ".\n")
            out.append(f"```text\n{_usage(sub)}\n```\n")
            if rows := _options(sub):
                out.append(_table(["Argument", "What it does"], rows))
            targets = [
                f"`{t.usage()}`"
                for t in makefile
                if (module, name or None) in t.ran or (not name and module in dict(t.ran))
            ]
            if targets:
                out.append("In development: " + ", ".join(targets) + ".\n")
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
        "commands.md": commands_page(),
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
