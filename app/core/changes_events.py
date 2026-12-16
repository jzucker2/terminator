"""Counting GET /changes answers, for Prometheus.

The route calls `answered` with its request and result. It records into the app's Metrics
(app.state.metrics) when METRICS_ENABLED, and does nothing otherwise, so this module never
imports prometheus_client (see app/core/metrics.py). Counts by result only.
"""

from typing import Any

from starlette.requests import Request

# The `component` label (app.core.metrics.API, not imported: see above).
API = "api"
# changes: what changed since the cursor; reset: the app has to pull everything (no cursor, an
# old one, or too much changed).
RESULTS = ("changes", "reset")


def answered(request: Request, result: str) -> None:
    m: Any = getattr(request.app.state, "metrics", None)
    if m is not None:
        m.changes_requests.labels(API, result).inc()
