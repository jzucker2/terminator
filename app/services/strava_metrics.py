"""Metrics for every response from Strava's API: counts by status, endpoint and caller, and
Strava's own rate-limit headers.

`strava.new_client` adds `record_response` to each client's requests session as a response
hook, so every call stravalib makes is seen, in the API and the worker alike. What made the
call comes from `calls_strava_as`, a decorator on the strava service functions that call
Strava ("sync", "rename", ...); anything else is "other".

Both processes count into Redis (app/core/counters.py) and the API's /metrics reads them, so
nothing here imports prometheus_client. The hook runs inside every Strava request: it never
raises (a lost count is logged, never a failed call) and sends Redis its writes in one round
trip, on a client of its own that gives up after REDIS_TIMEOUT_S.

Strava answers with its rate limits and how much of them is used, for 15 minutes and the
day, for all requests and for reads (X-RateLimit-Limit/-Usage, X-ReadRateLimit-Limit/-Usage:
"<15 minutes>,<day>"). The latest answer for each scope is kept in Redis (RATE_LIMIT_KEY),
with its own time, and served as gauges; `rate_limits` treats usage from an earlier window as
0 (Strava's 15-minute windows start at 0, 15, 30 and 45 minutes past the hour, its days at
midnight UTC), so a quiet hour doesn't keep showing the last busy window's usage.
"""

import functools
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import requests
import structlog
from redis import Redis

from app.core import counters
from app.core import time as server_time
from app.core.config import get_settings

log = structlog.get_logger(__name__)

RATE_LIMIT_KEY = "strava:rate-limit"
# How long the hook waits for Redis to connect, and then to answer: it runs inside every
# Strava call (renames and edits in the API too), which a hung Redis mustn't hold up.
REDIS_TIMEOUT_S = 0.5
# (header prefix, scope label): all requests, and reads only.
_SCOPES = (("X-RateLimit", "all"), ("X-ReadRateLimit", "read"))
WINDOWS = ("15m", "daily")

_caller: ContextVar[str] = ContextVar("strava_caller", default="other")


def calls_strava_as[**P, R](caller: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Label the Strava calls made inside the decorated function with `caller` (one of
    counters.STRAVA_CALLERS). The outermost labelled function wins: a sync's token refresh
    is the sync's."""

    def decorate(func: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            if _caller.get() != "other":  # already labelled by an outer function
                return func(*args, **kwargs)
            token = _caller.set(caller)
            try:
                return func(*args, **kwargs)
            finally:
                _caller.reset(token)

        return wrapper

    return decorate


def endpoint(url: str) -> str:
    """The endpoint a Strava URL calls, ids replaced: /activities/{id}. "other" if it isn't
    one we know (counters.STRAVA_ENDPOINTS), so the label stays a small fixed set."""
    path = urlsplit(url).path.removeprefix("/api/v3").rstrip("/")
    path = re.sub(r"/(\d+|[a-z]\d+)(?=/|$)", "/{id}", path)
    return path if path in counters.STRAVA_ENDPOINTS else "other"


@functools.cache
def _redis() -> Redis:
    """The hook's own Redis client (the queue's has no timeouts): a write that takes longer
    than REDIS_TIMEOUT_S is given up, so the count is lost rather than the call held up."""
    return Redis.from_url(
        get_settings().redis_url,
        socket_timeout=REDIS_TIMEOUT_S,
        socket_connect_timeout=REDIS_TIMEOUT_S,
    )


def _numbers(response: requests.Response, header: str) -> list[int] | None:
    """A rate-limit header's numbers, one per window, or None if it's missing or odd."""
    parts = (response.headers.get(header) or "").split(",")
    if len(parts) != len(WINDOWS) or not all(p.strip().isdigit() for p in parts):
        return None
    return [int(p) for p in parts]


def _limits(response: requests.Response, at: int) -> dict[str, str]:
    """Strava's rate-limit headers as fields: all_15m_limit, all_15m_used, ..., and when each
    scope was answered (all_at, read_at). A scope counts only when both its headers (limit and
    usage) are there and readable, and its fields are always written together with its time,
    so a scope Strava didn't answer for this time keeps its own, older, time: its usage reads
    as 0 once its window has passed, never as current."""
    fields: dict[str, str] = {}
    for prefix, scope in _SCOPES:
        limits = _numbers(response, f"{prefix}-Limit")
        usage = _numbers(response, f"{prefix}-Usage")
        if limits is None or usage is None:
            continue
        for window, limit, used in zip(WINDOWS, limits, usage, strict=True):
            fields[f"{scope}_{window}_limit"] = str(limit)
            fields[f"{scope}_{window}_used"] = str(used)
        fields[f"{scope}_at"] = str(at)
    return fields


def record_response(response: requests.Response, *args: Any, **kwargs: Any) -> None:
    """requests' response hook: count the response and keep Strava's rate-limit headers, in
    one round trip to Redis (a pipeline). Never raises."""
    try:
        caller = _caller.get()
        pipe = _redis().pipeline(transaction=False)
        counters.add(
            pipe,
            counters.STRAVA_RESPONSES,
            status=str(response.status_code),
            endpoint=endpoint(response.request.url or response.url),
            caller=caller,
        )
        if response.status_code == 429:
            counters.add(pipe, counters.STRAVA_RATE_LIMITED, caller=caller)
        if fields := _limits(response, int(server_time.now().timestamp())):
            pipe.hset(RATE_LIMIT_KEY, mapping=fields)  # type: ignore[arg-type]
        pipe.execute()
    except Exception as e:  # noqa: BLE001 (a metric must never fail the call it measures)
        log.warning("strava_metrics.record_failed", error=type(e).__name__)


@dataclass(frozen=True)
class RateLimit:
    scope: str  # all, read
    window: str  # 15m, daily
    limit: int
    used: int


def _window_start(t: datetime, window: str) -> datetime:
    t = t.astimezone(UTC)
    if window == "15m":
        return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


def rate_limits(redis: Redis, now: datetime | None = None) -> list[RateLimit]:
    """Strava's rate limits and their use, as of its last answer: usage from an earlier window
    than now's is 0 (that window has reset). Empty until Strava has answered once. Raises
    RedisError if Redis can't be read."""
    stored = {
        (k.decode() if isinstance(k, bytes) else k): v
        for k, v in redis.hgetall(RATE_LIMIT_KEY).items()
    }
    try:
        values = {k: int(v) for k, v in stored.items()}
    except ValueError:
        return []
    now = now or server_time.now()
    found = []
    for _, scope in _SCOPES:
        if (answered := values.get(f"{scope}_at")) is None:
            continue
        at = datetime.fromtimestamp(answered, UTC)
        for window in WINDOWS:
            limit = values.get(f"{scope}_{window}_limit")
            used = values.get(f"{scope}_{window}_used")
            if limit is None or used is None:
                continue
            if _window_start(at, window) < _window_start(now, window):
                used = 0  # answered in an earlier window, which has reset since
            found.append(RateLimit(scope, window, limit, used))
    return found
