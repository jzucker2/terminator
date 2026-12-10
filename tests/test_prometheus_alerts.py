"""docs/prometheus/: alerts.yml and grafana-dashboard.json are well formed, and every metric
they use is one /metrics serves, so renaming or removing a metric can't leave an alert that
silently never fires or an empty panel; and alerts.test.yml tests every alert."""

import json
import re
from pathlib import Path

import pytest
import yaml

from tests.test_metrics import mclient, metrics_app, scrape_headers  # noqa: F401 (fixtures)

DOCS = Path(__file__).resolve().parent.parent / "docs" / "prometheus"
ALERTS = DOCS / "alerts.yml"
ALERT_TESTS = DOCS / "alerts.test.yml"
DASHBOARD = DOCS / "grafana-dashboard.json"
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
    "topk",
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


async def served_metrics(metrics_app, mclient, scrape_headers) -> set[str]:
    """Every metric name /metrics serves, once there's something to serve: a request (for the
    HTTP metrics) and an answer from Strava (for its rate limits)."""
    from app.services import strava_metrics
    from tests.test_strava_metrics import LIMITS, _response

    await mclient.get("/health/live")
    redis = metrics_app.state.test_queue.connection
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(strava_metrics, "_redis", lambda: redis)
        url = "https://www.strava.com/api/v3/athlete"
        strava_metrics.record_response(_response(200, url, LIMITS))
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    return {
        re.split(r"[{ ]", line, maxsplit=1)[0]
        for line in body.splitlines()
        if line and not line.startswith("#")
    }


async def test_alerts_only_use_metrics_that_are_served(metrics_app, mclient, scrape_headers):
    served = await served_metrics(metrics_app, mclient, scrape_headers)
    for rule in _rules():
        unknown = _metric_names(rule["expr"]) - served - PROMETHEUS_SERIES
        assert not unknown, f"{rule['alert']} uses metrics /metrics doesn't serve: {unknown}"


def test_every_alert_has_promtool_tests_that_fire_it_and_keep_it_quiet():
    """alerts.test.yml (run by `make alerts-check`) shows each alert firing at least once, and
    staying quiet at least once, so a rule that can never fire (or always does) is caught."""
    fires: set[str] = set()
    quiet: set[str] = set()
    for test in yaml.safe_load(ALERT_TESTS.read_text())["tests"]:
        for check in test.get("alert_rule_test", []):
            (fires if check["exp_alerts"] else quiet).add(check["alertname"])
    names = {rule["alert"] for rule in _rules()}
    assert names - fires == set(), "alerts no test fires"
    assert names - quiet == set(), "alerts no test keeps quiet"
    assert fires | quiet <= names, "tests for alerts that don't exist"


def _dashboard_panels() -> list[dict]:
    return [p for p in json.loads(DASHBOARD.read_text())["panels"] if p["type"] != "row"]


def test_the_dashboard_is_well_formed():
    data = json.loads(DASHBOARD.read_text())
    assert data["uid"] == "terminator"  # stable, so re-importing replaces it
    assert [v["name"] for v in data["templating"]["list"]] == ["datasource", "job"]
    ids = [p["id"] for p in data["panels"]]
    assert len(ids) == len(set(ids))
    taken: set[tuple[int, int]] = set()
    for p in data["panels"]:
        g = p["gridPos"]
        assert g["x"] + g["w"] <= 24, p["title"]
        cells = {(g["x"] + dx, g["y"] + dy) for dx in range(g["w"]) for dy in range(g["h"])}
        assert not cells & taken, f"{p['title']} overlaps another panel"
        taken |= cells
    for p in _dashboard_panels():
        assert p["title"] and p["description"], p["id"]
        assert p["datasource"]["uid"] == "${datasource}", p["title"]
        for target in p["targets"]:
            assert '{job=~"$job"' in target["expr"], p["title"]


async def test_the_dashboard_only_uses_metrics_that_are_served(
    metrics_app, mclient, scrape_headers
):
    served = await served_metrics(metrics_app, mclient, scrape_headers)
    for p in _dashboard_panels():
        for target in p["targets"]:
            unknown = _metric_names(target["expr"]) - served - PROMETHEUS_SERIES
            assert not unknown, f"{p['title']} uses metrics /metrics doesn't serve: {unknown}"
