"""Prometheus metrics for the API process.

Only `create_app` imports this module, and only when METRICS_ENABLED is true, so the worker
(`python -m app.worker`) and migrations (`alembic`) never load it or prometheus_client.

Each app gets its own CollectorRegistry instead of prometheus_client's global one, so
building the app twice (as tests do) can't fail with duplicate metric names, and nothing
registered by a library ends up on /metrics by accident.

The API runs as one uvicorn process (`fastapi run`, no --workers), so in-memory metrics are
complete. With several worker processes each would report only its own counts and
prometheus_client's multiprocess mode would be needed.
"""

import time

from fastapi import APIRouter, Depends, Response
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
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.deps import require_api_key
from app.models.api_key import ApiKeyScope

METRICS_PATH = "/metrics"
# Label for requests that matched no route (404s, scanners). Using the raw path would make
# a new time series for every URL anyone tries.
UNMATCHED = "unmatched"
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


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
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "http_request_duration_seconds",
            "Time from receiving a request to finishing its response",
            ["method", "route"],
            registry=self.registry,
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
        )
        self.in_progress = Gauge(
            "http_requests_in_progress",
            "HTTP requests being handled right now",
            ["method"],
            registry=self.registry,
        )

    def render(self) -> bytes:
        return generate_latest(self.registry)


class MetricsMiddleware:
    """Pure ASGI middleware (not BaseHTTPMiddleware, which runs the app in a separate task
    and can break context variables and streaming). It only wraps `send` to read the
    status, so the request runs exactly as it would without it.

    prometheus_client metrics are thread-safe, so routes running in the threadpool and
    concurrent async requests update them safely.
    """

    def __init__(self, app: ASGIApp, metrics: Metrics, api_prefix: str = "") -> None:
        self.app = app
        self.metrics = metrics
        self.api_prefix = api_prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope["method"] if scope["method"] in METHODS else "other"
        # If the app raises before responding, the server answers 500.
        status_code = 500

        async def send_and_record_status(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        in_progress = self.metrics.in_progress.labels(method)
        in_progress.inc()
        start = time.perf_counter()
        try:
            await self.app(scope, receive, send_and_record_status)
        finally:
            elapsed = time.perf_counter() - start
            in_progress.dec()
            route = self._route(scope)
            if route != METRICS_PATH:
                self.metrics.requests.labels(method, route, str(status_code)).inc()
                self.metrics.duration.labels(method, route).observe(elapsed)

    def _route(self, scope: Scope) -> str:
        """The matched route's template, e.g. /api/v1/activities/{activity_id}."""
        # The router sets scope["route"] once a route matches. FastAPI gives the route as
        # declared, without the prefix it was included under (/api/v1), so add that back.
        path = getattr(scope.get("route"), "path", None)
        if not path:
            return UNMATCHED
        prefix = self.api_prefix
        if prefix and scope["path"].startswith(prefix + "/") and not path.startswith(prefix):
            path = prefix + path
        return str(path)


def metrics_router(metrics: Metrics) -> APIRouter:
    router = APIRouter()
    # Only an API key with the metrics scope gets in (see app/services/api_keys.py).
    scraper = Depends(require_api_key(ApiKeyScope.metrics))

    @router.get(METRICS_PATH, include_in_schema=False, dependencies=[scraper])
    async def get_metrics() -> Response:
        # Collecting reads /proc for the process metrics, so do it off the event loop.
        body = await run_in_threadpool(metrics.render)
        return Response(body, media_type=CONTENT_TYPE_LATEST)

    return router
