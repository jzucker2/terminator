"""Counting Apple Health samples received, for Prometheus.

The upload route calls `samples` with its request and result. It records into the app's
Metrics (app.state.metrics) when METRICS_ENABLED, and does nothing otherwise, so this module
never imports prometheus_client (see app/core/metrics.py). Only counts by result: never a
value, a kind or a user.
"""

from typing import Any

from starlette.requests import Request

# The `component` label (app.core.metrics.API, not imported: see above).
API = "api"
RESULTS = ("stored", "updated", "unchanged", "deleted", "refused")


def samples(request: Request, counts: dict[str, int]) -> None:
    """Add each result's count (keys from RESULTS)."""
    m: Any = getattr(request.app.state, "metrics", None)
    if m is None:
        return
    for result in RESULTS:
        if counts.get(result):
            m.apple_health_samples.labels(API, result).inc(counts[result])
