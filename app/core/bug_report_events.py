"""Counting bug reports received, for Prometheus.

POST /bug-reports calls `received` with its request and result. It records into the app's
Metrics (app.state.metrics) when METRICS_ENABLED, and does nothing otherwise, so this module
never imports prometheus_client (see app/core/metrics.py). Counts by source and result only:
never who sent one or what it says.
"""

from typing import Any

from starlette.requests import Request

# The `component` label (app.core.metrics.API, not imported: see above).
API = "api"
# stored: a new report; duplicate: sent again with a client_id already stored (nothing new);
# rate_limited: over the user's reports a day; full: the user has the most stored already.
RESULTS = ("stored", "duplicate", "rate_limited", "full")
# Who wrote it (models.bug_report.BugReportSource): a person, or the app from a crash report.
SOURCES = ("user", "crash_report")


def received(request: Request, source: str, result: str) -> None:
    m: Any = getattr(request.app.state, "metrics", None)
    if m is not None:
        m.bug_reports.labels(API, source, result).inc()
