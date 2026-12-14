"""Counting logins, sign-ups and "log out everywhere" for Prometheus.

Routes call these with their request. They record into the app's Metrics (app.state.metrics)
when METRICS_ENABLED, and do nothing otherwise, so this module never imports
prometheus_client (see app/core/metrics.py).
"""

from typing import Any, Literal

from starlette.requests import Request

Via = Literal["web", "api", "device", "pairing", "refresh"]
LoginResult = Literal["success", "failure", "inactive", "rate_limited"]
SignupResult = Literal["success", "rejected", "rate_limited"]


# The `component` label of these metrics (app.core.metrics.API, not imported: see above).
API = "api"


def _metrics(request: Request) -> Any:
    return getattr(request.app.state, "metrics", None)


def login(request: Request, via: Via, result: LoginResult) -> None:
    if (m := _metrics(request)) is not None:
        m.logins.labels(API, via, result).inc()


def signup(request: Request, result: SignupResult) -> None:
    if (m := _metrics(request)) is not None:
        m.signups.labels(API, result).inc()


def logout_everywhere(request: Request, by: Literal["self", "admin"]) -> None:
    if (m := _metrics(request)) is not None:
        m.logouts_everywhere.labels(API, by).inc()
