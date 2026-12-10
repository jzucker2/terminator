"""docs/prometheus/alerts.yml: well formed, and every metric it uses is one /metrics serves,
so renaming or removing a metric can't leave an alert that silently never fires."""

import re
from pathlib import Path

import yaml

from tests.test_metrics import mclient, metrics_app, scrape_headers  # noqa: F401 (fixtures)

ALERTS = Path(__file__).resolve().parent.parent / "docs" / "prometheus" / "alerts.yml"
# PromQL's functions, aggregations and keywords, as they appear in the rules.
PROMQL_WORDS = {
    "sum",
    "by",
    "without",
    "on",
    "ignoring",
    "and",
    "or",
    "unless",
    "rate",
    "increase",
    "delta",
    "absent",
    "max",
    "min",
    "avg",
    "count",
    "histogram_quantile",
    "min_over_time",
    "max_over_time",
    "avg_over_time",
    "time",
}
# Series Prometheus makes itself, not served by /metrics.
PROMETHEUS_SERIES = {"up"}
SEVERITIES = {"critical", "warning", "info"}
# Alerts are grouped by what needs looking at, with a matching `component` label to route on.
COMPONENTS = ("api", "worker", "infra")


def _rules() -> list[dict]:
    data = yaml.safe_load(ALERTS.read_text())
    return [rule for group in data["groups"] for rule in group["rules"]]


def _metric_names(expr: str) -> set[str]:
    """The metric names an expression uses: words outside {label matchers}, [ranges] and
    grouping clauses (`by (kind)`) that aren't PromQL's own, and aren't numbers."""
    grouping = r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)"
    durations = r"\boffset\s+\d+[smhdwy]\b"  # offset 26h
    bare = re.sub(rf"\{{[^}}]*\}}|\[[^\]]*\]|\"[^\"]*\"|{grouping}|{durations}", " ", expr)
    words = set(re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", bare))
    return words - PROMQL_WORDS


def test_every_rule_is_complete():
    data = yaml.safe_load(ALERTS.read_text())
    names = [rule["alert"] for rule in _rules()]
    assert len(names) == len(set(names)), "alert names must be unique"
    assert [group["name"] for group in data["groups"]] == [f"terminator-{c}" for c in COMPONENTS]
    for group in data["groups"]:
        for rule in group["rules"]:
            assert rule["labels"]["component"] == group["name"].removeprefix("terminator-")
    for rule in _rules():
        assert set(rule) <= {"alert", "expr", "for", "labels", "annotations"}, rule["alert"]
        assert rule["alert"].startswith("Terminator")
        assert rule["labels"]["severity"] in SEVERITIES, rule["alert"]
        assert rule["annotations"]["summary"] and rule["annotations"]["description"]
        if "for" in rule:
            assert re.fullmatch(r"\d+[smhd]", rule["for"]), rule["alert"]


def test_the_counters_unreadable_alert_is_there():
    exprs = {rule["alert"]: rule["expr"] for rule in _rules()}
    assert exprs["TerminatorCountersUnreadable"] == "terminator_counters_unreadable > 0"


async def test_alerts_only_use_metrics_that_are_served(metrics_app, mclient, scrape_headers):
    await mclient.get("/health/live")  # so the HTTP metrics have a series
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    served = {
        re.split(r"[{ ]", line, maxsplit=1)[0]
        for line in body.splitlines()
        if line and not line.startswith("#")
    }
    for rule in _rules():
        unknown = _metric_names(rule["expr"]) - served - PROMETHEUS_SERIES
        assert not unknown, f"{rule['alert']} uses metrics /metrics doesn't serve: {unknown}"
