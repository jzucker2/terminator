"""Limits on login failures and sign-ups, counted in Redis (shared by every API process).

Fixed windows: a key counts events and expires when its window ends. Sync (redis-py), so
call these with run_in_threadpool from async routes.
"""

from dataclasses import dataclass

from redis import Redis

from app.core.config import get_settings

PREFIX = "ratelimit:"


@dataclass(frozen=True)
class Limit:
    key: str
    max_events: int
    window_s: int


def login_limits(email: str, ip: str) -> list[Limit]:
    s = get_settings()
    return [
        Limit(f"login:email:{email.lower()}", s.login_max_failures_per_email, s.login_window_s),
        Limit(f"login:ip:{ip}", s.login_max_failures_per_ip, s.login_window_s),
    ]


def signup_limit(ip: str) -> Limit:
    return Limit(f"signup:ip:{ip}", get_settings().signups_per_ip_per_hour, 3600)


def retry_after(redis: Redis, limits: list[Limit]) -> int:
    """Seconds until every limit allows another event; 0 if they already do."""
    wait = 0
    for limit in limits:
        key = PREFIX + limit.key
        count = redis.get(key)
        if count is not None and int(count) >= limit.max_events:
            ttl = int(redis.ttl(key))
            wait = max(wait, ttl if ttl > 0 else limit.window_s)
    return wait


def count(redis: Redis, limits: list[Limit]) -> None:
    """Record one event against each limit."""
    with redis.pipeline() as pipe:
        for limit in limits:
            key = PREFIX + limit.key
            pipe.incr(key)
            pipe.expire(key, limit.window_s, nx=True)  # the window starts at the first event
        pipe.execute()


def clear(redis: Redis, limits: list[Limit]) -> None:
    redis.delete(*(PREFIX + limit.key for limit in limits))
