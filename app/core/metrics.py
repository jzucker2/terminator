"""Prometheus metrics for the API process.

prometheus-fastapi-instrumentator does the instrumenting: its pure ASGI middleware resolves
each request's route template (e.g. /api/v1/activities/{activity_id}) and status. We give it
our own metric functions (`Instrumentator.add`), so the metrics live on this app's registry
and unknown HTTP methods share one label. We don't use its `expose()`: our /metrics route
requires an API key.

Only `create_app` imports this module, and only when METRICS_ENABLED is true, so the worker
(`python -m app.worker`) and migrations (`alembic`) never load it or prometheus_client.

Each app gets its own CollectorRegistry instead of prometheus_client's global one, so
building the app twice (as tests do) can't fail with duplicate metric names. That's also why
the instrumentator's in-progress gauge is off: it always registers on the global registry.

The API runs as one uvicorn process (`fastapi run`, no --workers), so in-memory metrics are
complete. With several worker processes each would report only its own counts and
prometheus_client's multiprocess mode would be needed.
"""

from collections.abc import Callable

import structlog
from fastapi import APIRouter, Depends, FastAPI, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    Info,
    generate_latest,
)
from prometheus_client.gc_collector import GCCollector
from prometheus_client.platform_collector import PlatformCollector
from prometheus_client.process_collector import ProcessCollector
from prometheus_fastapi_instrumentator import Instrumentator
from prometheus_fastapi_instrumentator import metrics as instrumentator_metrics
from prometheus_fastapi_instrumentator.routing import get_route_name
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from app.api.deps import QueueDep, SessionDep, require_api_key
from app.models.api_key import ApiKeyScope
from app.services.jobs import kind_counts
from app.services.users import user_counts

log = structlog.get_logger(__name__)

METRICS_PATH = "/metrics"
AUTH_VIAS = ("web", "api", "device", "refresh")
LOGIN_RESULTS = ("success", "failure", "inactive", "rate_limited")
SIGNUP_RESULTS = ("success", "rejected", "rate_limited")
# Requests that match no route (404s, scanners) are all labelled handler="none" by the
# instrumentator; the raw path would make a new time series for every URL anyone tries.
UNMATCHED = "none"
# Any other method is labelled "other", for the same reason: clients can send any method.
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def handler_label(info: instrumentator_metrics.Info) -> str:
    """The route template to label a request with; never a raw path.

    The instrumentator gives the template, or "none" when nothing matched, with one
    exception: a request that only matches after adding or removing a trailing slash (which
    Starlette answers with a 307 redirect) gets the raw path, ids included. Anyone could make
    unbounded time series that way, without logging in. That's the only way the label is a
    path while no route ran, so label those with the template they redirect to.
    """
    handler = info.modified_handler
    scope = info.request.scope
    if handler == UNMATCHED or scope.get("route") is not None:
        return handler  # a template (a route ran) or already "none"
    path = scope.get("path", "")
    toggled = path[:-1] if path.endswith("/") else path + "/"
    target = get_route_name(Request({**scope, "path": toggled}), should_include_root_path=False)
    return target or UNMATCHED


class Metrics:
    """The API's metrics, on a registry of their own."""

    def __init__(self, version: str) -> None:
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        PlatformCollector(registry=self.registry)
        GCCollector(registry=self.registry)
        Info("app", "Running app version", registry=self.registry).info({"version": version})
        self.requests = Counter(
            "http_requests",
            "HTTP requests handled, by route template and response status",
            ["method", "handler", "status"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "http_request_duration_seconds",
            "Time from receiving a request to finishing its response",
            ["method", "handler"],
            registry=self.registry,
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
        )
        # Logins aren't stored, so there's no "active sessions" figure; these count events.
        # Recorded through app.core.auth_events, which works with metrics on or off.
        self.logins = Counter(
            "auth_logins",
            "Login attempts, by how (web, api, refresh) and outcome",
            ["via", "result"],
            registry=self.registry,
        )
        self.signups = Counter(
            "auth_signups", "Sign-up attempts, by outcome", ["result"], registry=self.registry
        )
        self.logouts_everywhere = Counter(
            "auth_logouts_everywhere",
            'Times every login of a user was ended, by who did it ("self" or "admin")',
            ["by"],
            registry=self.registry,
        )
        self.users = Gauge(
            "users",
            "Accounts by state (active, inactive, superuser, strava_linked), at scrape time",
            ["state"],
            registry=self.registry,
        )
        self.jobs = Gauge(
            "jobs",
            "Background jobs by source, kind and state (waiting, running, failed, finished), "
            "across all users, at scrape time",
            ["source", "kind", "state"],
            registry=self.registry,
        )
        # The jobs series the last scrape set, so the next can drop any that went away.
        self.jobs_labels: set[tuple[str, str, str]] = set()
        # Start every series at 0, so rates and alerts work before the first event.
        for via in AUTH_VIAS:
            for result in LOGIN_RESULTS:
                self.logins.labels(via, result)
        for result in SIGNUP_RESULTS:
            self.signups.labels(result)
        for by in ("self", "admin"):
            self.logouts_everywhere.labels(by)

    def record(self) -> Callable[[instrumentator_metrics.Info], None]:
        """The instrumentator calls this once per finished request."""

        def record(info: instrumentator_metrics.Info) -> None:
            method = info.method if info.method in METHODS else "other"
            handler = handler_label(info)
            self.requests.labels(method, handler, info.modified_status).inc()
            self.duration.labels(method, handler).observe(info.modified_duration)

        return record

    def instrument(self, app: FastAPI) -> None:
        """Add the instrumentator's middleware to `app`, recording into these metrics."""
        Instrumentator(
            registry=self.registry,
            should_group_status_codes=False,  # 200 and 401, not 2xx and 4xx
            excluded_handlers=[f"^{METRICS_PATH}$"],  # don't count scrapes
        ).add(self.record()).instrument(app)

    def render(self) -> bytes:
        return generate_latest(self.registry)


def metrics_router(metrics: Metrics) -> APIRouter:
    router = APIRouter()
    # Only an API key with the metrics scope gets in (see app/services/api_keys.py).
    scraper = Depends(require_api_key(ApiKeyScope.metrics))

    @router.get(METRICS_PATH, include_in_schema=False, dependencies=[scraper])
    async def get_metrics(session: SessionDep, queue: QueueDep) -> Response:
        for state, n in (await user_counts(session)).items():
            metrics.users.labels(state).set(n)
        # Every registered kind is reported (at 0 too), so alerts work before the first job.
        # Without Redis the other metrics still matter, so the jobs gauge just goes missing
        # (rather than showing stale counts) and the scrape succeeds.
        try:
            rows = await run_in_threadpool(kind_counts, queue)
        except RedisError as e:
            log.warning("metrics.jobs_unavailable", error=type(e).__name__)
            metrics.jobs.clear()
            metrics.jobs_labels = set()
        else:
            current: set[tuple[str, str, str]] = set()
            for row in rows:
                for state in ("waiting", "running", "failed", "finished"):
                    metrics.jobs.labels(row.source, row.kind, state).set(getattr(row, state))
                    current.add((row.source, row.kind, state))
            # A kind no longer reported (an old release's job, now expired from Redis) would
            # otherwise keep its last count until the API restarts.
            for labels in metrics.jobs_labels - current:
                metrics.jobs.remove(*labels)
            metrics.jobs_labels = current
        # Collecting reads /proc for the process metrics, so do it off the event loop.
        body = await run_in_threadpool(metrics.render)
        return Response(body, media_type=CONTENT_TYPE_LATEST)

    return router
