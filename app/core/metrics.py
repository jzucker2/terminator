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

from collections.abc import Callable, Iterator
from dataclasses import dataclass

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
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.gc_collector import GCCollector
from prometheus_client.platform_collector import PlatformCollector
from prometheus_client.process_collector import ProcessCollector
from prometheus_client.registry import Collector
from prometheus_fastapi_instrumentator import Instrumentator
from prometheus_fastapi_instrumentator import metrics as instrumentator_metrics
from prometheus_fastapi_instrumentator.routing import get_route_name
from redis import Redis
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from app.api.deps import QueueDep, SessionDep, require_api_key
from app.core import apple_health_events, bug_report_events, changes_events, counters
from app.core.config import get_settings
from app.models.api_key import ApiKeyScope
from app.services import bug_reports, changes, server_settings, strava_metrics, webhooks
from app.services.activities import activity_counts
from app.services.jobs import kind_counts
from app.services.users import user_counts
from app.worker import followups

log = structlog.get_logger(__name__)

METRICS_PATH = "/metrics"
# Every metric of terminator's own starts with this (Prometheus's naming guide: one application
# prefix, then the subject). The HTTP metrics keep the instrumentator's standard names, and
# prometheus_client's process_* and python_* theirs, so ready-made dashboards work.
NAMESPACE = "terminator"
# Which process counted or measured each of terminator's own metrics, as their `component`
# label: everything is served by the API's /metrics, so the scrape target can't tell. Counts
# in Redis (app/core/counters.py) carry the process that made them ("worker" for jobs, "api"
# for Strava calls the API makes). "api" too for what the API counts as it happens, and what
# it reads from the database or Redis at each scrape.
API = counters.API
WORKER = counters.WORKER
AUTH_VIAS = ("web", "api", "device", "pairing", "refresh")
LOGIN_RESULTS = ("success", "failure", "inactive", "rate_limited")
SIGNUP_RESULTS = ("success", "rejected", "rate_limited")
APPLE_HEALTH_RESULTS = apple_health_events.RESULTS
BUG_REPORT_RESULTS = bug_report_events.RESULTS
BUG_REPORT_SOURCES = bug_report_events.SOURCES
CHANGES_RESULTS = changes_events.RESULTS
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


def _api_gauge(name: str, documentation: str, value: float) -> GaugeMetricFamily:
    """A gauge the API measured at this scrape (component="api")."""
    family = GaugeMetricFamily(name, documentation, labels=["component"])
    family.add_metric([API], value)
    return family


@dataclass(frozen=True)
class RedisReading:
    """What a scrape read from Redis about the worker's side."""

    counters: counters.Values
    details: followups.DetailsState
    strava_limits: list[strava_metrics.RateLimit]


class RedisCollector(Collector):
    """Serves the last scrape's RedisReading: the counters in Redis (app/core/counters.py),
    where full details jobs stand, and Strava's rate limits. Nothing at all when Redis
    couldn't be read, so alerts on absent() notice, rather than counts that look current."""

    def __init__(self) -> None:
        self.reading: RedisReading | None = None

    def collect(self) -> Iterator[Metric]:
        reading = self.reading
        if reading is None:
            return
        for counter in counters.COUNTERS:
            family = CounterMetricFamily(
                f"{NAMESPACE}_{counter.name}",
                counter.help,
                labels=("component", *counter.labels),
            )
            for values, value in counters.label_values(reading.counters.samples, counter):
                family.add_metric(values, value)  # component (stored with the count) first
            yield family
        yield _api_gauge(
            f"{NAMESPACE}_counters_unreadable",
            "Fields of the counters in Redis (metrics:counters) that couldn't be read "
            "at this scrape, so were skipped; should be 0 (see the logs: counters.unreadable)",
            reading.counters.unreadable,
        )
        d = reading.details
        yield _api_gauge(
            f"{NAMESPACE}_details_paused",
            "1 while full details jobs wait out a Strava rate limit (15 minutes), else 0",
            int(d.paused),
        )
        yield _api_gauge(
            f"{NAMESPACE}_details_slots_used",
            "Full details start times given out for today (UTC), of "
            "terminator_details_slots_per_day",
            d.slots_today,
        )
        limit = GaugeMetricFamily(
            f"{NAMESPACE}_strava_rate_limit",
            "Strava's rate limit, as of its last answer for that scope, by scope (all requests, "
            "or reads) and window (15m, daily); absent until Strava has answered",
            labels=["component", "scope", "window"],
        )
        used = GaugeMetricFamily(
            f"{NAMESPACE}_strava_rate_limit_used",
            "How much of terminator_strava_rate_limit is used, as of Strava's last answer for "
            "that scope (0 once that window has reset: 15 minutes, or midnight UTC)",
            labels=["component", "scope", "window"],
        )
        for r in reading.strava_limits:
            limit.add_metric([API, r.scope, r.window], r.limit)
            used.add_metric([API, r.scope, r.window], r.used)
        yield limit
        yield used
        yield _api_gauge(
            f"{NAMESPACE}_details_trickle_claimed",
            "How much of tonight's terminator_details_trickle_per_night the nightly trickle "
            "has claimed",
            d.trickle_claimed,
        )


class Metrics:
    """The API's metrics, on a registry of their own."""

    def __init__(self, version: str) -> None:
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        PlatformCollector(registry=self.registry)
        GCCollector(registry=self.registry)
        Info("build", "The running version", namespace=NAMESPACE, registry=self.registry).info(
            {"component": API, "version": version}
        )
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
            "Login attempts, by how (web, api, device, pairing: a QR code, refresh) and outcome",
            ["component", "via", "result"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.signups = Counter(
            "auth_signups",
            "Sign-up attempts, by outcome",
            ["component", "result"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.logouts_everywhere = Counter(
            "auth_logouts_everywhere",
            'Times every login of a user was ended, by who did it ("self" or "admin")',
            ["component", "by"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        # Recorded through app.core.apple_health_events: counts only, never values or kinds.
        self.apple_health_samples = Counter(
            "apple_health_samples",
            "Apple Health samples received, by result (stored: new, updated, unchanged, "
            "deleted, refused)",
            ["component", "result"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        # Recorded through app.core.bug_report_events: counts by source and result, never
        # content.
        self.bug_reports = Counter(
            "bug_reports",
            "Bug reports sent by the phone app, by source (user: written by a person, "
            "crash_report: sent by the app from a crash or hang iOS reported) and result "
            "(stored: new, duplicate: sent again with a client_id already stored, rate_limited: "
            "over a user's reports a day, full: a user's most stored already; each source has "
            "its own limits)",
            ["component", "source", "result"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        # Recorded through app.core.changes_events.
        self.changes_requests = Counter(
            "changes_requests",
            "GET /changes answers, by result (changes: what changed since the app's cursor; "
            "reset: it has to pull everything)",
            ["component", "result"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.deletions_kept = Gauge(
            "deletions_kept",
            "Deletion records kept for GET /changes (cleared after 30 days by the worker), at "
            "scrape time",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.bug_reports_stored = Gauge(
            "bug_reports_stored",
            "Bug reports stored, waiting for a superuser to read and delete them, at scrape time",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        # Gauges with a `state` label only where the states don't overlap, so summing over
        # it means something; a subset (superusers, activities missing details) is its own.
        self.users = Gauge(
            "users",
            "Accounts by state (active, inactive), at scrape time",
            ["component", "state"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.superusers = Gauge(
            "superusers",
            "Active accounts that are superusers, of terminator_users, at scrape time",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.strava_accounts = Gauge(
            "strava_accounts",
            "Linked Strava accounts, at scrape time",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.jobs = Gauge(
            "jobs",
            "Background jobs by source, kind and state (waiting, running, failed, finished), "
            "across all users, at scrape time",
            ["component", "source", "kind", "state"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        # Two counts over strava_activities at each scrape: they grow with it, the one
        # exception to keeping scrapes cheap (agreed; see AGENTS.md's metrics rules).
        self.activities = Gauge(
            "activities",
            "Stored Strava activities, at scrape time",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.activities_missing_details = Gauge(
            "activities_missing_details",
            "Stored Strava activities that backfills and the trickle would still fetch full "
            "details for (none yet, or from an older details version), of "
            "terminator_activities, at scrape time",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        # Read through a partial index, so cheap however big strava_activities gets.
        self.activities_unlisted = Gauge(
            "activities_unlisted",
            "Stored Strava activities a sync didn't list, waiting for a deletion check to ask "
            "Strava about them, at scrape time (0 while STRAVA_FORGET_UNLISTED is off)",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.webhooks = Gauge(
            "webhooks",
            "Users' outbound webhooks by state (active, paused), at scrape time",
            ["component", "state"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.details_slots_per_day = Gauge(
            "details_slots_per_day",
            "STRAVA_DETAILS_PER_DAY: full details start times given out a day, at most",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.trickle_per_night = Gauge(
            "details_trickle_per_night",
            "The nightly full details trickle's number (server setting; 0 = off)",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.strava_nightly_syncs_enabled = Gauge(
            "strava_nightly_syncs_enabled",
            "1 while the nightly full syncs run (STRAVA_NIGHTLY_SYNCS on and the Strava webhook "
            "off), else 0",
            ["component"],
            namespace=NAMESPACE,
            registry=self.registry,
        )
        self.redis = RedisCollector()
        self.registry.register(self.redis)
        # The jobs series the last scrape set, so the next can drop any that went away.
        self.jobs_labels: set[tuple[str, str, str, str]] = set()
        # Start every series at 0, so rates and alerts work before the first event.
        for via in AUTH_VIAS:
            for result in LOGIN_RESULTS:
                self.logins.labels(API, via, result)
        for result in SIGNUP_RESULTS:
            self.signups.labels(API, result)
        for by in ("self", "admin"):
            self.logouts_everywhere.labels(API, by)
        for result in APPLE_HEALTH_RESULTS:
            self.apple_health_samples.labels(API, result)
        for source in BUG_REPORT_SOURCES:
            for result in BUG_REPORT_RESULTS:
                self.bug_reports.labels(API, source, result)
        for result in CHANGES_RESULTS:
            self.changes_requests.labels(API, result)
        # The Strava webhook's refusals too, so TerminatorStravaWebhookRefused sees the first.
        settings = get_settings()
        if settings.strava_webhook_enabled:
            webhook = f"{settings.api_v1_prefix}/strava/webhook/{{token}}"
            for method in ("GET", "POST"):
                for status in ("403", "404"):
                    self.requests.labels(method, webhook, status)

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


def _read_redis(redis: Redis) -> RedisReading:
    return RedisReading(
        counters.read(redis), followups.details_state(redis), strava_metrics.rate_limits(redis)
    )


def metrics_router(metrics: Metrics) -> APIRouter:
    router = APIRouter()
    # Only an API key with the metrics scope gets in (see app/services/api_keys.py).
    scraper = Depends(require_api_key(ApiKeyScope.metrics))

    @router.get(METRICS_PATH, include_in_schema=False, dependencies=[scraper])
    async def get_metrics(session: SessionDep, queue: QueueDep) -> Response:
        users = await user_counts(session)
        for state in ("active", "inactive"):
            metrics.users.labels(API, state).set(users[state])
        metrics.superusers.labels(API).set(users["superuser"])
        metrics.strava_accounts.labels(API).set(users["strava_linked"])
        activities = await activity_counts(session)
        metrics.activities.labels(API).set(activities["stored"])
        metrics.activities_missing_details.labels(API).set(activities["missing_details"])
        metrics.activities_unlisted.labels(API).set(activities["unlisted"])
        metrics.bug_reports_stored.labels(API).set(await bug_reports.stored_count(session))
        metrics.deletions_kept.labels(API).set(await changes.kept_count(session))
        for state, n in (await webhooks.webhook_counts(session)).items():
            metrics.webhooks.labels(API, state).set(n)
        metrics.details_slots_per_day.labels(API).set(get_settings().strava_details_per_day)
        metrics.trickle_per_night.labels(API).set(await server_settings.adetails_per_night(session))
        nightly = get_settings().nightly_syncs_run
        metrics.strava_nightly_syncs_enabled.labels(API).set(int(nightly))
        # Every registered kind is reported (at 0 too), so alerts work before the first job.
        # Without Redis the other metrics still matter, so the jobs gauge just goes missing
        # (rather than showing stale counts) and the scrape succeeds.
        try:
            rows = await run_in_threadpool(kind_counts, queue)
        except RedisError as e:
            log.warning("metrics.jobs_unavailable", error=type(e).__name__)
            metrics.jobs.clear()
            metrics.jobs_labels = set()
            metrics.redis.reading = None
        else:
            current: set[tuple[str, str, str, str]] = set()
            for row in rows:
                for state in ("waiting", "running", "failed", "finished"):
                    metrics.jobs.labels(API, row.source, row.kind, state).set(getattr(row, state))
                    current.add((API, row.source, row.kind, state))
            # A kind no longer reported (an old release's job, now expired from Redis) would
            # otherwise keep its last count until the API restarts.
            for labels in metrics.jobs_labels - current:
                metrics.jobs.remove(*labels)
            metrics.jobs_labels = current
            try:
                metrics.redis.reading = await run_in_threadpool(_read_redis, queue.connection)
            except RedisError as e:
                log.warning("metrics.counters_unavailable", error=type(e).__name__)
                metrics.redis.reading = None
        # Collecting reads /proc for the process metrics, so do it off the event loop.
        body = await run_in_threadpool(metrics.render)
        return Response(body, media_type=CONTENT_TYPE_LATEST)

    return router
