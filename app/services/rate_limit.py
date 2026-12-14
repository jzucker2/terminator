"""Limits on login failures and sign-ups, counted in Redis (shared by every API process).

Fixed windows: a key counts events and expires when its window ends. Sync (redis-py), so
call these with run_in_threadpool from async routes.
"""

from dataclasses import dataclass

from redis import Redis

from app.core.config import get_settings
from app.core.security import verify_password

PREFIX = "ratelimit:"


@dataclass(frozen=True)
class Limit:
    key: str
    max_events: int
    window_s: int


def normalize_email(email: str) -> str:
    """How accounts store emails, so every spelling of one address shares one counter."""
    return email.strip().lower()


def login_limits(email: str, ip: str) -> list[Limit]:
    s = get_settings()
    return [
        Limit(
            f"login:email:{normalize_email(email)}",
            s.login_max_failures_per_email,
            s.login_window_s,
        ),
        Limit(f"login:ip:{ip}", s.login_max_failures_per_ip, s.login_window_s),
    ]


def pairing_limits(ip: str) -> list[Limit]:
    """Pairing codes tried from an address (POST /auth/device-pair): wrong ones count with
    the address's failed logins."""
    return login_limits("", ip)[1:]


def signup_limit(ip: str) -> Limit:
    return Limit(f"signup:ip:{ip}", get_settings().signups_per_ip_per_hour, 3600)


def hit(redis: Redis, limits: list[Limit]) -> int:
    """Record one event against each limit, atomically, and return the seconds until every
    limit allows another (0 if this event was within all of them, so it may go ahead).

    Counting first and checking the new total means overlapping requests can't all see a
    count under the cap: each gets its own number from INCR. A refused event is taken back from
    every limit, so it uses none of them up: retrying a locked email doesn't drain the address's
    limit (which would lock out everyone else behind that address). The window starts at the
    first event (EXPIRE NX), so nothing here extends it.
    """
    with redis.pipeline() as pipe:
        for limit in limits:
            key = PREFIX + limit.key
            pipe.incr(key)
            pipe.expire(key, limit.window_s, nx=True)
            pipe.ttl(key)
        results = pipe.execute()
    wait = 0
    for i, limit in enumerate(limits):
        total, ttl = int(results[3 * i]), int(results[3 * i + 2])
        if total > limit.max_events:
            wait = max(wait, ttl if ttl > 0 else limit.window_s)
    if wait:
        refund(redis, limits)
    return wait


def refund(redis: Redis, limits: list[Limit]) -> None:
    """Take back an event `hit` recorded that turned out not to count (a correct password)."""
    for limit in limits:
        key = PREFIX + limit.key
        if int(redis.decr(key)) <= 0:
            # Nothing left, or the window ended in between and DECR made a key with no expiry.
            redis.delete(key)


def clear(redis: Redis, limits: list[Limit]) -> None:
    redis.delete(*(PREFIX + limit.key for limit in limits))


class TooManyFailuresError(Exception):
    """The login limits are used up: wait `wait` seconds."""

    def __init__(self, wait: int) -> None:
        super().__init__(f"try again in {wait} s")
        self.wait = wait


def password_again(redis: Redis, email: str, hashed: str, password: str, ip: str) -> bool:
    """Check a logged-in user's password again (changing it, deleting the account). A wrong
    one counts against the login limits, like a failed login, so a stolen login can't be used
    to guess the password. Raises TooManyFailuresError while those are used up."""
    limits = login_limits(email, ip)
    if wait := hit(redis, limits):
        raise TooManyFailuresError(wait)
    if not verify_password(password, hashed):
        return False
    refund(redis, limits)
    return True
