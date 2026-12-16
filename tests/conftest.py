"""Test setup.

Uses a real Postgres (testcontainers, or TEST_DATABASE_URL if set, e.g. in CI)
with migrations applied, and fakeredis with a synchronous RQ queue so jobs run
inline. Strava is never called: tests swap `strava.new_client` for a fake.

The database tests run in parallel (pytest-xdist, `make test`): each worker has a Postgres of
its own (`database_url`), since tests empty the tables after each one. Tests marked
`no_database` (the Google Cloud script tests, name tidying) start no Postgres, and run in a
parallel run of their own (`make test-scripts`). docs/testing.md has how long each takes.
"""

import os
from collections.abc import AsyncIterator, Iterator

import pytest
from cryptography.fernet import Fernet

os.environ.update(
    ENVIRONMENT="test",
    SECRET_KEY="test-secret-key-that-is-long-enough-for-hs256",
    TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    STRAVA_CLIENT_ID="12345",
    STRAVA_CLIENT_SECRET="test-client-secret",
    STRAVA_WEBHOOK_ENABLED="true",
    STRAVA_WEBHOOK_VERIFY_TOKEN="test-webhook-token-0123",
    REDIS_URL="redis://unused:6379/0",
)

from app.core.config import Settings

# Never read the developer's .env: settings such as TIMEZONE there would change results.
Settings.model_config["env_file"] = None


@pytest.fixture(scope="session")
def database_url(worker_id: str) -> Iterator[str]:
    """A database of this process's own: tests empty the tables after each one, so parallel
    workers (pytest-xdist's `-n`) can't share one. Each worker starts its own Postgres
    (testcontainers); with TEST_DATABASE_URL, each gets a database of its own on that server
    (its name plus `_gw0`, ...), made fresh."""
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield url if worker_id == "master" else _worker_database(url, worker_id)
        return
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("postgres:17-alpine", driver="psycopg") as pg:
        yield pg.get_connection_url()


def _worker_database(url: str, worker_id: str) -> str:
    """A fresh database for one xdist worker on TEST_DATABASE_URL's server."""
    from sqlalchemy import create_engine, make_url, text

    base = make_url(url)
    name = f"{base.database}_{worker_id}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    return base.set(database=name).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def _migrated_db(database_url: str) -> None:
    os.environ["DATABASE_URL"] = database_url
    from alembic.config import Config

    from alembic import command
    from app.core.config import get_settings

    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture(scope="session")
def app(_migrated_db: None):
    from app.main import create_app

    return create_app()


@pytest.fixture
def queue(app, monkeypatch):
    import fakeredis
    from rq import Queue

    from app.worker import followups, jobs
    from app.worker.queue import get_queue, get_redis

    q = Queue("test", connection=fakeredis.FakeRedis(), is_async=False)
    app.dependency_overrides[get_queue] = lambda: q
    app.dependency_overrides[get_redis] = lambda: q.connection  # rate limits
    # Jobs queue follow-ups themselves: onto whichever queue the test uses (an override of
    # the API's, such as an async one, included).
    monkeypatch.setattr(followups, "get_queue", lambda: app.dependency_overrides[get_queue]())
    monkeypatch.setattr(jobs, "get_queue", lambda: app.dependency_overrides[get_queue]())
    yield q
    app.dependency_overrides.pop(get_queue, None)
    app.dependency_overrides.pop(get_redis, None)


@pytest.fixture(autouse=True)
def _clean_tables(request: pytest.FixtureRequest) -> Iterator[None]:
    """Migrates the database once (the first test that needs it starts Postgres), and empties
    the tables after each test; nothing for a `no_database` test."""
    if request.node.get_closest_marker("no_database"):
        yield
        return
    request.getfixturevalue("_migrated_db")
    yield
    from sqlalchemy import text

    from app.core.db import get_sync_engine

    with get_sync_engine().begin() as conn:
        tables = "api_keys, strava_activities, strava_gear, strava_accounts, users"
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))


@pytest.fixture
async def client(app, queue) -> AsyncIterator:
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def auth_headers(client) -> dict[str, str]:
    await client.post(
        "/api/v1/auth/register", json={"email": "runner@example.com", "password": "hunter2hunter2"}
    )
    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": "hunter2hunter2"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def clock(monkeypatch):
    """Runs the app on a chosen day: `clock(datetime(2026, 12, 7, 12, tzinfo=UTC))` sets what
    `app.core.time.now` (and so "today" and "this week") returns. Tests that depend on the
    day should use it, so they pass whatever day they run."""
    from datetime import datetime

    from app.core import time as server_time

    def set_now(when: datetime) -> None:
        monkeypatch.setattr(server_time, "now", lambda: when)

    return set_now


@pytest.fixture
def in_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count in Redis as the worker does (its entry point calls counters.set_component)."""
    from app.core import counters

    monkeypatch.setattr(counters, "_component", counters.WORKER)
