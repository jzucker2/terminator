"""Prometheus metrics: on in the API, never loaded by the worker or migrations."""

import asyncio
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient
from prometheus_fastapi_instrumentator.middleware import PrometheusInstrumentatorMiddleware

from app.core.config import Settings
from app.core.metrics import UNMATCHED
from app.core.version import get_version
from app.main import create_app
from tests.test_api_keys import make_key

ROOT = Path(__file__).resolve().parent.parent
# Modules that only the API should ever load.
API_ONLY = (
    "prometheus_client",
    "prometheus_fastapi_instrumentator",
    "app.core.metrics",
    "app.main",
)


def _app(**settings) -> FastAPI:
    return create_app(Settings(**settings))  # type: ignore[call-arg]


async def _client(app: FastAPI, *, raise_app_exceptions: bool = True) -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    return AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture
def metrics_app(_migrated_db) -> FastAPI:
    """A fresh app per test, so counts start at zero, with jobs in fakeredis."""
    import fakeredis
    from rq import Queue

    from app.worker.queue import get_queue

    app = _app(metrics_enabled=True)
    fake_queue = Queue("test", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: fake_queue
    app.state.test_queue = fake_queue
    return app


@pytest.fixture
async def mclient(metrics_app) -> AsyncIterator[AsyncClient]:
    async with await _client(metrics_app) as c:
        yield c


@pytest.fixture
def scrape_headers(_migrated_db) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_key()}"}


def _sample(app: FastAPI, name: str, **labels: str) -> float | None:
    return app.state.metrics.registry.get_sample_value(name, labels)


def _requests(app: FastAPI, handler: str, status: str, method: str = "GET") -> float | None:
    return _sample(app, "http_requests_total", method=method, handler=handler, status=status)


# --- The endpoint ---------------------------------------------------------------------


async def test_metrics_endpoint_counts_by_route_template(metrics_app, mclient, scrape_headers):
    await mclient.get("/health/live")
    await mclient.get("/health/live")
    await mclient.get(f"/api/v1/activities/{uuid.uuid4()}")  # 401: no token
    await mclient.get("/no/such/path")

    assert (await mclient.get("/metrics")).status_code == 401  # needs an API key
    r = await mclient.get("/metrics", headers=scrape_headers)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    body = r.text
    assert f'terminator_build_info{{component="api",version="{get_version()}"}} 1.0' in body
    assert "http_request_duration_seconds_bucket" in body
    # Every kind of job, even with none yet.
    assert 'terminator_jobs{component="api",kind="weather",source="nws",state="failed"} 0.0' in body
    assert (
        'terminator_jobs{component="api",kind="strava_sync",source="strava",state="waiting"} 0.0'
        in body
    )

    assert any(m.cls is PrometheusInstrumentatorMiddleware for m in metrics_app.user_middleware)
    assert _requests(metrics_app, "/health/live", "200") == 2
    # The template, not the id, so each activity doesn't make a new time series.
    assert _requests(metrics_app, "/api/v1/activities/{activity_id}", "401") == 1
    assert _requests(metrics_app, UNMATCHED, "404") == 1
    timed = _sample(
        metrics_app, "http_request_duration_seconds_count", method="GET", handler="/health/live"
    )
    assert timed == 2
    # Scrapes aren't counted.
    assert "/metrics" not in {
        s.labels.get("handler")
        for m in metrics_app.state.metrics.registry.collect()
        for s in m.samples
    }


async def test_strava_webhook_refusals_start_at_zero(metrics_app, mclient):
    """So TerminatorStravaWebhookRefused (an increase) sees the very first one."""
    webhook = "/api/v1/strava/webhook/{token}"
    for method in ("GET", "POST"):
        for status in ("403", "404"):
            assert _requests(metrics_app, webhook, status, method) == 0
    await mclient.post("/api/v1/strava/webhook/wrong-token-wrong-token", json={})
    assert _requests(metrics_app, webhook, "404", "POST") == 1


async def test_unknown_methods_share_one_label(metrics_app, mclient):
    await mclient.request("BREW", "/health/live")
    assert _requests(metrics_app, "/health/live", "405", method="other") == 1


async def test_trailing_slash_redirects_are_labelled_by_template(metrics_app, mclient):
    # Starlette redirects /x/ to /x. The instrumentator labels those with the raw path, so
    # without our fix every id would make a new time series, without logging in.
    for _ in range(5):
        r = await mclient.get(f"/api/v1/activities/{uuid.uuid4()}/")
        assert r.status_code == 307
    await mclient.get("/health/live/")
    assert _requests(metrics_app, "/api/v1/activities/{activity_id}", "307") == 5
    assert _requests(metrics_app, "/health/live", "307") == 1


def _known_handlers(app: FastAPI) -> set[str]:
    """Every route template the app serves, plus "none". Each with a trailing slash too: since
    prometheus-fastapi-instrumentator 8.1.1, a request redirected to drop one (FastAPI's
    `redirect_slashes`) is labelled with its route's template and the slash, never the raw
    path."""
    paths = {UNMATCHED, "/metrics", "/health/live", "/health/ready", "/version", "/docs"}
    paths |= {f"/api/v1{p}" if not p.startswith("/api/v1") else p for p in app.openapi()["paths"]}
    paths |= {"/api/v1/openapi.json", "/docs/oauth2-redirect", "/redoc"}
    return paths | {f"{p}/" for p in paths if p != UNMATCHED}


async def test_handler_labels_are_always_templates(metrics_app, mclient):
    """Odd requests must never put a raw path (or an id) into a label."""
    some_id = uuid.uuid4()
    paths = [
        f"/api/v1/activities/{some_id}",
        f"/api/v1/activities/{some_id}/",
        f"/api/v1/activities/{some_id}//",
        f"//api/v1/activities/{some_id}",
        f"/api/v1/activities/{some_id}?x=1",
        "/api/v1/activities/",
        "/api/v1/gear/g123/",
        "/api/v1/gear/g123/extra",
        f"/api/v1/jobs/{some_id}/",
        f"/api/v1/api-keys/{some_id}/",
        f"/no/such/{some_id}",
        f"/no/such/{some_id}/",
        "/metrics/",
        "/health/live/",
        "/version/",
        "/api/v1/strava/webhook/test-webhook-token-0123",  # the token is a secret
        "/api/v1/strava/webhook/test-webhook-token-0123?hub.verify_token=x",
        "/api/v1/strava/webhook/not-the-token-at-all",
    ]
    for path in paths:
        for method in ("GET", "POST", "DELETE", "BREW"):
            await mclient.request(method, path)
    labels = {
        s.labels["handler"]
        for m in metrics_app.state.metrics.registry.collect()
        for s in m.samples
        if "handler" in s.labels
    }
    assert labels, "nothing was recorded"
    assert labels <= _known_handlers(metrics_app), labels - _known_handlers(metrics_app)
    assert not any(str(some_id) in label for label in labels)
    assert not any("token-0123" in label or "not-the-token" in label for label in labels)


async def test_metrics_not_in_openapi(mclient):
    r = await mclient.get("/api/v1/openapi.json")
    assert "/metrics" not in r.json()["paths"]


async def test_disabled_means_no_endpoint_and_no_middleware(_migrated_db):
    app = _app(metrics_enabled=False)
    assert not hasattr(app.state, "metrics")
    assert all(m.cls is not PrometheusInstrumentatorMiddleware for m in app.user_middleware)
    async with await _client(app) as c:
        assert (await c.get("/metrics")).status_code == 404
        assert (await c.get("/health/live")).status_code == 200


async def test_apps_have_separate_registries(_migrated_db):
    # Building the app twice must not fail with "Duplicated timeseries".
    a, b = _app(metrics_enabled=True), _app(metrics_enabled=True)
    assert a.state.metrics.registry is not b.state.metrics.registry
    async with await _client(a) as c:
        await c.get("/health/live")
    assert _requests(a, "/health/live", "200") == 1
    assert _requests(b, "/health/live", "200") is None


# --- Async, threads and failures ------------------------------------------------------


@pytest.fixture
def busy_app(metrics_app) -> Iterator[tuple[FastAPI, list[int], set[int]]]:
    """Test routes: one async, one sync (FastAPI runs it in its threadpool). Each records how
    many handlers were running at once, to show the requests really overlapped."""
    running = [0]
    peak: list[int] = []
    threads: set[int] = set()
    lock = threading.Lock()

    def enter() -> None:
        with lock:
            running[0] += 1
            peak.append(running[0])

    def leave() -> None:
        with lock:
            running[0] -= 1

    @metrics_app.get("/t/async")
    async def slow_async() -> dict[str, bool]:
        enter()
        await asyncio.sleep(0.02)
        leave()
        return {"ok": True}

    @metrics_app.get("/t/sync")
    def slow_sync() -> dict[str, bool]:
        enter()
        with lock:
            threads.add(threading.get_ident())
        time.sleep(0.02)
        leave()
        return {"ok": True}

    yield metrics_app, peak, threads


async def test_concurrent_async_and_threadpool_requests(busy_app, mclient):
    app, peak, threads = busy_app
    n = 25
    responses = await asyncio.gather(
        *(mclient.get("/t/async") for _ in range(n)),
        *(mclient.get("/t/sync") for _ in range(n)),
    )
    assert all(r.status_code == 200 and r.json() == {"ok": True} for r in responses)
    # Every request counted exactly once, from the event loop and from threads alike.
    assert _requests(app, "/t/async", "200") == n
    assert _requests(app, "/t/sync", "200") == n
    # They really overlapped, and sync routes really ran on several threads...
    assert max(peak) > 1
    assert len(threads) > 1
    assert threading.get_ident() not in threads  # ...not on the event loop's thread


async def test_unhandled_error_is_counted_as_500_and_still_raised(metrics_app):
    @metrics_app.get("/t/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    # The middleware doesn't swallow the exception...
    async with await _client(metrics_app) as c:
        with pytest.raises(RuntimeError, match="boom"):
            await c.get("/t/boom")
    # ...and the server still answers 500.
    async with await _client(metrics_app, raise_app_exceptions=False) as c:
        assert (await c.get("/t/boom")).status_code == 500
    assert _requests(metrics_app, "/t/boom", "500") == 2


async def test_streaming_responses_pass_through(metrics_app, mclient):
    async def chunks() -> AsyncIterator[bytes]:
        for i in range(3):
            await asyncio.sleep(0.01)
            yield f"chunk{i};".encode()

    @metrics_app.get("/t/stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(chunks(), media_type="text/plain")

    r = await mclient.get("/t/stream")
    assert r.text == "chunk0;chunk1;chunk2;"
    assert _requests(metrics_app, "/t/stream", "200") == 1
    # Timed until the last chunk was sent, not just until the response started.
    total = _sample(
        metrics_app, "http_request_duration_seconds_sum", method="GET", handler="/t/stream"
    )
    assert total is not None and total >= 0.03


# --- Other processes never load metrics -----------------------------------------------
# Each runs in a fresh interpreter (this one has already imported the API), with
# METRICS_ENABLED=true to show the setting can't switch metrics on outside the API.


def _run(code: str, **env: str) -> str:
    result = subprocess.run(  # noqa: S603  (our own test scripts, run with this interpreter)
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=ROOT,
        env={**os.environ, "METRICS_ENABLED": "true", **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _check_not_loaded(code: str) -> str:
    """Run `code`, then fail if it loaded any API-only module."""
    check = f"""
loaded = [m for m in {API_ONLY!r} if m in sys.modules]
assert not loaded, f"loaded: {{loaded}}"
print("ok")
"""
    return _run(textwrap.dedent(code) + check)


def test_worker_runs_jobs_without_loading_metrics(_migrated_db):
    # The real `python -m app.worker` entrypoint, on fakeredis, in burst mode so it exits.
    out = _check_not_loaded(
        """
        import sys

        import fakeredis
        from rq import Queue, SimpleWorker

        import app.worker.__main__ as entry
        from app.worker import jobs

        redis = fakeredis.FakeRedis()
        queue = Queue("default", connection=redis)
        # A real app job that uses the database (no such athlete, so no Strava call).
        event = {"object_type": "athlete", "aspect_type": "update", "owner_id": 1,
                 "object_id": 1, "updates": {"authorized": "false"}}
        job = queue.enqueue(jobs.handle_strava_event, event)

        class BurstWorker(SimpleWorker):
            def work(self, **kwargs):
                return super().work(**{**kwargs, "burst": True, "with_scheduler": False})

        entry.TerminatorWorker = BurstWorker
        entry.get_redis = lambda: redis
        entry.get_queue = lambda: queue
        entry.main()

        job.refresh()
        assert job.is_finished, job.get_status()
        assert job.return_value()["object_type"] == "athlete"
        """
    )
    assert out.strip().endswith("ok")


def test_migrations_run_without_loading_metrics(_migrated_db):
    # What the migrate container runs (`alembic upgrade head`), plus `alembic check`.
    out = _check_not_loaded(
        """
        import sys

        from alembic import command
        from alembic.config import Config

        command.upgrade(Config("alembic.ini"), "head")
        command.check(Config("alembic.ini"))
        """
    )
    assert out.strip().endswith("ok")


def test_api_with_metrics_disabled_never_imports_prometheus(_migrated_db):
    out = _run(
        """
        import sys

        import app.main
        assert not hasattr(app.main.app.state, "metrics")
        loaded = [m for m in ("prometheus_client", "app.core.metrics") if m in sys.modules]
        assert not loaded, loaded
        print("ok")
        """,
        METRICS_ENABLED="false",
    )
    assert out.strip().endswith("ok")


def test_api_with_metrics_enabled_loads_them(_migrated_db):
    # The other side of the checks above: they'd pass trivially if metrics never loaded.
    out = _run(
        """
        import sys

        import app.main
        assert app.main.app.state.metrics is not None
        assert "prometheus_client" in sys.modules
        print("ok")
        """
    )
    assert out.strip().endswith("ok")


async def test_jobs_gauge_counts_by_kind_and_state(metrics_app, mclient, scrape_headers):
    from app.worker import jobs
    from app.worker.queue import enqueue

    queue = metrics_app.state.test_queue
    enqueue(queue, jobs.sync_strava_activities, "u1")
    enqueue(queue, jobs.sync_strava_activities, "u2")
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert (
        'terminator_jobs{component="api",kind="strava_sync",source="strava",state="waiting"} 2.0'
        in body
    )
    assert (
        'terminator_jobs{component="api",kind="strava_sync",source="strava",state="running"} 0.0'
        in body
    )


async def test_scrape_works_without_redis(metrics_app, mclient, scrape_headers):
    """Redis down: the scrape still answers, without the jobs gauge (never stale counts)."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from app.worker.queue import get_queue

    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert 'state="waiting"' in body

    class DownQueue:
        def __getattr__(self, name: str) -> object:
            raise RedisConnectionError("down")

    metrics_app.dependency_overrides[get_queue] = DownQueue
    r = await mclient.get("/metrics", headers=scrape_headers)
    assert r.status_code == 200
    assert "terminator_users{" in r.text
    assert "terminator_jobs{" not in r.text


async def test_jobs_gauge_drops_kinds_that_went_away(
    metrics_app, mclient, scrape_headers, monkeypatch
):
    """A kind Redis no longer holds (an old release's job, expired) leaves the gauge."""
    from app.core import metrics as metrics_module
    from app.models.job import JobKindCounts
    from app.services.jobs import kind_counts

    old = JobKindCounts(
        source="strava", kind="old_kind", waiting=0, running=0, failed=3, finished=0
    )
    monkeypatch.setattr(metrics_module, "kind_counts", lambda q: [*kind_counts(q), old])
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert (
        'terminator_jobs{component="api",kind="old_kind",source="strava",state="failed"} 3.0'
        in body
    )

    monkeypatch.setattr(metrics_module, "kind_counts", kind_counts)
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert "old_kind" not in body
    assert (
        'terminator_jobs{component="api",kind="strava_sync",source="strava",state="failed"} 0.0'
        in body
    )


@pytest.mark.parametrize(
    ("nightly", "webhook", "served"), [(True, False, 1), (True, True, 0), (False, False, 0)]
)
async def test_nightly_syncs_enabled_only_while_on_and_the_webhook_off(
    metrics_app, mclient, scrape_headers, monkeypatch, nightly, webhook, served
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "strava_nightly_syncs", nightly)
    monkeypatch.setattr(get_settings(), "strava_webhook_enabled", webhook)
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert f'terminator_strava_nightly_syncs_enabled{{component="api"}} {served}.0' in body


async def test_worker_counters_and_details_state_are_served(
    metrics_app, mclient, scrape_headers, in_worker
):
    """What the worker counts in Redis, and where details jobs stand, at scrape time."""
    from app.core import counters
    from app.worker import followups

    redis = metrics_app.state.test_queue.connection
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    # Every known series from the start, at 0, so alerts work before anything happens.
    assert 'terminator_details_fetches_total{component="worker",result="rate_limited"} 0.0' in body
    assert 'terminator_gear_fetches_total{component="worker",result="error"} 0.0' in body
    assert 'terminator_details_queued_total{by="trickle",component="worker"} 0.0' in body
    assert 'terminator_details_trickle_started_total{component="worker"} 0.0' in body
    assert (
        'terminator_air_quality_history_lookups_total{component="worker",result="deferred"} 0.0'
        in body
    )
    assert (
        'terminator_open_meteo_history_lookups_total{component="worker",result="queued"} 0.0'
        in body
    )
    assert (
        'terminator_conditions_lookups_total{component="worker",kind="open_meteo_weather",'
        'result="error"} 0.0' in body
    )
    assert 'terminator_activities_removed_total{by="webhook",component="worker"} 0.0' in body
    assert 'terminator_strava_nightly_syncs_started_total{component="worker"} 0.0' in body
    assert 'terminator_push_notifications_total{component="worker",result="auth_failed"} 0.0' in (
        body
    )
    assert 'terminator_apns_checks_total{component="worker",result="accepted"} 0.0' in body
    for result in ("sent", "stretched", "too_late", "auth_failed"):
        assert (
            f'terminator_stretch_reminders_total{{component="worker",result="{result}"}} 0.0'
            in body
        )
    for result in ("sent", "gone", "auth_failed"):
        assert (
            f'terminator_sync_done_notifications_total{{component="worker",result="{result}"}} 0.0'
            in body
        )
    for result in ("sent", "checked_in", "already_sent", "too_late", "auth_failed"):
        assert (
            f'terminator_check_in_reminders_total{{component="worker",result="{result}"}} 0.0'
            in body
        )
    assert (
        'terminator_strava_syncs_total{component="worker",kind="full",result="revoked"} 0.0' in body
    )
    # The webhook is on in tests, so the nightly syncs don't run.
    assert 'terminator_strava_nightly_syncs_enabled{component="api"} 0.0' in body
    assert 'terminator_details_paused{component="api"} 0.0' in body
    assert "terminator_details_slots_per_day " in body
    assert 'terminator_details_trickle_per_night{component="api"} 0.0' in body
    assert 'terminator_activities{component="api"} 0.0' in body
    assert 'terminator_activities_missing_details{component="api"} 0.0' in body
    assert 'terminator_activities_unlisted{component="api"} 0.0' in body

    counters.add(redis, counters.CONDITIONS_LOOKUPS, 3, kind="weather", result="stored")
    followups.pause_details(redis)
    followups.reserve_slots(redis, 2)
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert (
        'terminator_conditions_lookups_total{component="worker",kind="weather",result="stored"} 3.0'
        in body
    )
    assert 'terminator_details_paused{component="api"} 1.0' in body
    assert 'terminator_details_slots_used{component="api"} 2.0' in body
    assert "# TYPE terminator_conditions_lookups_total counter" in body


async def test_worker_counters_go_missing_without_redis(metrics_app, mclient, scrape_headers):
    from redis.exceptions import ConnectionError as RedisConnectionError

    from app.worker.queue import get_queue

    assert (
        "terminator_conditions_lookups_total"
        in (await mclient.get("/metrics", headers=scrape_headers)).text
    )

    class DownQueue:
        def __getattr__(self, name: str) -> object:
            raise RedisConnectionError("down")

    metrics_app.dependency_overrides[get_queue] = DownQueue
    r = await mclient.get("/metrics", headers=scrape_headers)
    assert r.status_code == 200
    assert (
        "terminator_conditions_lookups_total" not in r.text
        and "terminator_details_paused" not in r.text
    )
    # TerminatorRedisUnavailable fires on this one's absence (docs/prometheus/alerts.yml).
    assert "terminator_counters_unreadable" not in r.text
    assert "terminator_details_trickle_per_night" in r.text  # from the database, still there


async def test_webhooks_gauge_counts_active_and_paused(metrics_app, mclient, scrape_headers):
    from datetime import UTC, datetime

    from sqlmodel import select

    from app.core.db import sync_session
    from app.core.security import encrypt
    from app.models import User, Webhook

    with sync_session() as s:
        user = s.exec(select(User)).first()
        assert user is not None  # the key's owner
        for paused in (None, None, datetime.now(UTC)):
            s.add(
                Webhook(
                    user_id=user.id,
                    url="https://hooks.example.com/in",
                    secret_enc=encrypt("s"),
                    paused_at=paused,
                )
            )
        s.commit()
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert 'terminator_webhooks{component="api",state="active"} 2.0' in body
    assert 'terminator_webhooks{component="api",state="paused"} 1.0' in body


async def test_a_bad_counter_field_doesnt_break_the_scrape(
    metrics_app, mclient, scrape_headers, in_worker
):
    from app.core import counters

    redis = metrics_app.state.test_queue.connection
    counters.add(redis, counters.CONDITIONS_LOOKUPS, kind="weather", result="stored")
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert 'terminator_counters_unreadable{component="api"} 0.0' in body
    redis.hset(counters.COUNTERS_KEY, "followups{garbage", "x")
    r = await mclient.get("/metrics", headers=scrape_headers)
    assert r.status_code == 200
    assert 'terminator_counters_unreadable{component="api"} 1.0' in r.text
    assert (
        'terminator_conditions_lookups_total{component="worker",kind="weather",result="stored"} 1.0'
        in r.text
    )


async def test_metrics_serves_responses_rate_limits_and_429s(
    metrics_app, mclient, scrape_headers, monkeypatch
):
    from app.core import counters
    from app.services import strava_metrics
    from app.services.strava_metrics import calls_strava_as
    from tests.test_strava_metrics import LIMITS, _client

    redis = metrics_app.state.test_queue.connection
    monkeypatch.setattr(strava_metrics, "_redis", lambda: redis)
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    # 429s start at 0 for every caller of each process; no rate limit until Strava answers.
    for component, callers in counters.STRAVA_CALLERS.items():
        for caller in callers:
            series = f'{{caller="{caller}",component="{component}"}}'
            assert f"terminator_strava_rate_limited_total{series} 0.0" in body
    assert "terminator_strava_rate_limit{" not in body
    assert "# TYPE terminator_strava_responses_total counter" in body

    @calls_strava_as("rename")
    def rename():
        _client(200, LIMITS).get_athlete()

    rename()
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert (
        'terminator_strava_responses_total{caller="rename",component="api",endpoint="/athlete",'
        'status="200"} 1.0' in body
    )
    assert 'terminator_strava_rate_limit{component="api",scope="all",window="15m"} 200.0' in body
    assert (
        'terminator_strava_rate_limit_used{component="api",scope="read",window="daily"} 300.0'
        in body
    )


async def test_apple_health_samples_are_counted_by_result(metrics_app, mclient, scrape_headers):
    """Counts only: every result starts at 0, and an upload adds what happened to each."""
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    for result in ("stored", "updated", "unchanged", "deleted", "refused"):
        assert (
            f'terminator_apple_health_samples_total{{component="api",result="{result}"}} 0.0'
            in body
        )
    import fakeredis

    from app.worker.queue import get_redis

    redis = fakeredis.FakeRedis()
    metrics_app.dependency_overrides[get_redis] = lambda: redis  # for login rate limits
    await mclient.post(
        "/api/v1/auth/register", json={"email": "ada@example.com", "password": "hunter2hunter2"}
    )
    login = await mclient.post(
        "/api/v1/auth/login", data={"username": "ada@example.com", "password": "hunter2hunter2"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    def sample(id: str, value: float) -> dict[str, object]:
        return {"id": id, "type": "weight", "value": value, "date": "2026-12-01T08:00:00Z"}

    upload = "/api/v1/apple-health/samples"
    await mclient.post(upload, headers=headers, json={"samples": [sample("a", 70), sample("b", 0)]})
    await mclient.post(
        upload,
        headers=headers,
        json={"samples": [sample("a", 70), sample("c", 71)], "deleted": ["a"]},
    )

    def count(result: str) -> float | None:
        return _sample(
            metrics_app, "terminator_apple_health_samples_total", component="api", result=result
        )

    # The second upload deletes "a" first, so sending it again stores it anew.
    assert (count("stored"), count("updated"), count("unchanged")) == (3, 0, 0)
    assert (count("deleted"), count("refused")) == (1, 1)


async def test_bug_reports_are_counted_by_result(metrics_app, mclient, scrape_headers, monkeypatch):
    """Every source and result starts at 0; each report sent adds its source and result, and
    the stored gauge is read at each scrape."""
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    for source in ("user", "crash_report"):
        for result in ("stored", "duplicate", "rate_limited", "full"):
            series = f'component="api",result="{result}",source="{source}"'
            assert f"terminator_bug_reports_total{{{series}}} 0.0" in body
    assert 'terminator_bug_reports_stored{component="api"} 0.0' in body
    import fakeredis

    from app.services import bug_reports
    from app.worker.queue import get_redis

    redis = fakeredis.FakeRedis()
    metrics_app.dependency_overrides[get_redis] = lambda: redis
    await mclient.post(
        "/api/v1/auth/register", json={"email": "ada@example.com", "password": "hunter2hunter2"}
    )
    login = await mclient.post(
        "/api/v1/auth/login", data={"username": "ada@example.com", "password": "hunter2hunter2"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    url = "/api/v1/bug-reports"
    monkeypatch.setattr(bug_reports, "MAX_STORED", 2)
    await mclient.post(url, headers=headers, json={"report": "x", "client_id": "a"})
    await mclient.post(url, headers=headers, json={"report": "x", "client_id": "a"})
    await mclient.post(url, headers=headers, json={"report": "x"})
    await mclient.post(url, headers=headers, json={"report": "x"})  # full
    monkeypatch.setattr(bug_reports, "PER_DAY", 2)
    await mclient.post(url, headers=headers, json={"report": "x"})  # over the day's
    crash = {"report": "x", "source": "crash_report"}
    await mclient.post(url, headers=headers, json=crash)  # its own limits: stored

    def count(result: str, source: str = "user") -> float | None:
        return _sample(
            metrics_app,
            "terminator_bug_reports_total",
            component="api",
            source=source,
            result=result,
        )

    assert (count("stored"), count("duplicate"), count("full"), count("rate_limited")) == (
        2,
        1,
        1,
        1,
    )
    assert (count("stored", "crash_report"), count("full", "crash_report")) == (1, 0)
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert 'terminator_bug_reports_stored{component="api"} 3.0' in body


async def test_changes_answers_and_deletions_kept(metrics_app, mclient, scrape_headers):
    """GET /changes answers by result, every result from 0, and the deletion records kept,
    read at each scrape."""
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    for result in ("changes", "reset"):
        assert f'terminator_changes_requests_total{{component="api",result="{result}"}} 0.0' in body
    assert 'terminator_deletions_kept{component="api"} 0.0' in body
    from datetime import date

    import fakeredis
    from sqlmodel import delete, select

    from app.core.db import sync_session
    from app.models import AppleHealthDaily, User
    from app.worker.queue import get_redis

    redis = fakeredis.FakeRedis()
    metrics_app.dependency_overrides[get_redis] = lambda: redis
    await mclient.post(
        "/api/v1/auth/register", json={"email": "ada@example.com", "password": "hunter2hunter2"}
    )
    login = await mclient.post(
        "/api/v1/auth/login", data={"username": "ada@example.com", "password": "hunter2hunter2"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    cursor = (await mclient.get("/api/v1/changes", headers=headers)).json()["cursor"]
    await mclient.get("/api/v1/changes", headers=headers, params={"since": cursor})
    await mclient.get("/api/v1/changes", headers=headers, params={"since": cursor})
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == "ada@example.com")).one()
        s.add(AppleHealthDaily(user_id=user.id, kind="steps", day=date(2026, 12, 1), value=1))
        s.commit()
        s.exec(delete(AppleHealthDaily))
        s.commit()

    def count(result: str) -> float | None:
        return _sample(
            metrics_app, "terminator_changes_requests_total", component="api", result=result
        )

    assert (count("reset"), count("changes")) == (1, 2)
    body = (await mclient.get("/metrics", headers=scrape_headers)).text
    assert 'terminator_deletions_kept{component="api"} 1.0' in body
