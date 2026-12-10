"""Counting Strava's responses and keeping its rate-limit headers (app/services/strava_metrics.py).

Other tests replace stravalib's Client with FakeStrava, so the response hook never runs there;
these run a real Client against a fake transport (never Strava itself).
"""

from datetime import UTC, datetime

import fakeredis
import pytest
import requests
from requests.adapters import BaseAdapter
from stravalib import exc

from app.core import counters
from app.services import strava, strava_metrics
from app.services.strava_metrics import RateLimit, calls_strava_as, endpoint, rate_limits
from tests.test_counters import count

LIMITS = {
    "X-RateLimit-Limit": "200,2000",
    "X-RateLimit-Usage": "31,412",
    "X-ReadRateLimit-Limit": "100,1000",
    "X-ReadRateLimit-Usage": "12,300",
}


class FakeTransport(BaseAdapter):
    """Answers every request with `status` and `headers`, as Strava would."""

    def __init__(self, status: int = 200, headers: dict[str, str] | None = None) -> None:
        super().__init__()
        self.status = status
        self.headers = headers or {}

    def send(self, request, **kwargs):  # type: ignore[no-untyped-def,override]
        r = requests.Response()
        r.status_code = self.status
        r.headers.update({"Content-Type": "application/json", **self.headers})
        r._content = b'{"id": 1, "firstname": "A"}' if self.status == 200 else b"{}"
        r.request = request
        r.url = request.url
        return r

    def close(self) -> None:
        pass


@pytest.fixture
def redis(monkeypatch):
    r = fakeredis.FakeRedis()
    monkeypatch.setattr(strava_metrics, "_redis", lambda: r)
    return r


def _client(status: int = 200, headers: dict[str, str] | None = None):
    client = strava.new_client("token")
    client.protocol.rsession.mount("https://", FakeTransport(status, headers))
    return client


def _response(status: int, url: str, headers: dict[str, str] | None = None) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.headers.update(headers or {})
    r.request = requests.Request("GET", url).prepare()
    r.url = url
    return r


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.strava.com/api/v3/athlete", "/athlete"),
        (
            "https://www.strava.com/api/v3/athlete/activities?page=2&per_page=200",
            "/athlete/activities",
        ),
        ("https://www.strava.com/api/v3/activities/12345678901", "/activities/{id}"),
        ("https://www.strava.com/api/v3/activities/12345/", "/activities/{id}"),
        ("https://www.strava.com/api/v3/gear/b1234567", "/gear/{id}"),
        ("https://www.strava.com/api/v3/gear/g42", "/gear/{id}"),
        ("https://www.strava.com/oauth/token", "/oauth/token"),
        ("https://www.strava.com/oauth/deauthorize", "/oauth/deauthorize"),
        ("https://www.strava.com/api/v3/athletes/5/stats", "other"),
        ("https://www.strava.com/api/v3/activities/12/streams", "other"),
        ("https://www.strava.com/api/v3/segments/abc", "other"),
        ("", "other"),
    ],
)
def test_endpoints_have_ids_replaced_and_unknown_ones_are_other(url, expected):
    assert endpoint(url) == expected


def test_every_response_is_counted_by_status_endpoint_and_caller(redis):
    client = _client()

    @calls_strava_as("sync")
    def sync():
        return client.get_athlete()

    sync()
    client.get_athlete()  # not labelled
    assert count(redis, counters.STRAVA_RESPONSES, status="200", endpoint="/athlete", caller="sync")
    assert count(
        redis, counters.STRAVA_RESPONSES, status="200", endpoint="/athlete", caller="other"
    )
    assert count(redis, counters.STRAVA_RATE_LIMITED, caller="sync") == 0


def test_a_429_is_counted_as_rate_limited_too(redis):
    client = _client(429, LIMITS)

    @calls_strava_as("details")
    def details():
        return client.get_activity(42)

    with pytest.raises(exc.Fault, match="429"):  # stravalib raises; the count happens first
        details()
    labels = {"status": "429", "endpoint": "/activities/{id}", "caller": "details"}
    assert count(redis, counters.STRAVA_RESPONSES, **labels) == 1
    assert count(redis, counters.STRAVA_RATE_LIMITED, caller="details") == 1


def test_counts_carry_the_process_that_made_them(redis, monkeypatch):
    strava_metrics.record_response(_response(200, "https://www.strava.com/api/v3/athlete"))
    monkeypatch.setattr(counters, "_component", counters.WORKER)
    strava_metrics.record_response(_response(200, "https://www.strava.com/api/v3/athlete"))
    labels = {"status": "200", "endpoint": "/athlete", "caller": "other"}
    assert count(redis, counters.STRAVA_RESPONSES, component="api", **labels) == 1
    assert count(redis, counters.STRAVA_RESPONSES, component="worker", **labels) == 1


def test_the_outermost_caller_wins_and_is_reset_after():
    seen = []

    @calls_strava_as("refresh")
    def inner():
        seen.append(strava_metrics._caller.get())

    @calls_strava_as("sync")
    def outer():
        inner()
        raise RuntimeError

    with pytest.raises(RuntimeError):
        outer()
    inner()
    assert seen == ["sync", "refresh"]
    assert strava_metrics._caller.get() == "other"


def test_every_caller_used_is_a_known_one():
    """Each calls_strava_as label in app/services/strava.py is in STRAVA_CALLERS, so its
    rate-limited series starts at 0."""
    import inspect
    import re

    used = set(re.findall(r'@calls_strava_as\("(\w+)"\)', inspect.getsource(strava)))
    known = {c for callers in counters.STRAVA_CALLERS.values() for c in callers}
    assert used and used <= known


def test_rate_limit_headers_are_kept(redis):
    _client(200, LIMITS).get_athlete()
    now = datetime.now(UTC)
    assert set(rate_limits(redis, now)) == {
        RateLimit("all", "15m", 200, 31),
        RateLimit("all", "daily", 2000, 412),
        RateLimit("read", "15m", 100, 12),
        RateLimit("read", "daily", 1000, 300),
    }


def test_odd_or_missing_headers_keep_nothing(redis):
    _client(200, {"X-RateLimit-Limit": "200", "X-RateLimit-Usage": "a,b"}).get_athlete()
    _client(200).get_athlete()
    assert rate_limits(redis) == []
    assert not redis.exists(strava_metrics.RATE_LIMIT_KEY)


def _answer_at(when: datetime, headers: dict[str, str]) -> None:
    """Strava answering with these headers at `when`."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(strava_metrics.server_time, "now", lambda: when)
        url = "https://www.strava.com/api/v3/athlete"
        strava_metrics.record_response(_response(200, url, headers))


def test_usage_from_an_earlier_window_reads_as_zero(redis):
    _answer_at(datetime(2026, 12, 9, 10, 29, 59, tzinfo=UTC), LIMITS)
    used = {
        (r.scope, r.window): r.used
        for r in rate_limits(redis, datetime(2026, 12, 9, 10, 29, 59, tzinfo=UTC))
    }
    assert used == {
        ("all", "15m"): 31,
        ("all", "daily"): 412,
        ("read", "15m"): 12,
        ("read", "daily"): 300,
    }
    # A new 15 minutes (at :30): the 15-minute usage has reset, the day's hasn't.
    later = {
        (r.scope, r.window): r
        for r in rate_limits(redis, datetime(2026, 12, 9, 10, 30, tzinfo=UTC))
    }
    assert later[("all", "15m")].used == 0
    assert later[("all", "15m")].limit == 200
    assert later[("all", "daily")].used == 412
    # A new UTC day: both have.
    tomorrow = rate_limits(redis, datetime(2026, 12, 10, 0, 0, tzinfo=UTC))
    assert {r.used for r in tomorrow} == {0}


def test_a_scope_strava_didnt_answer_for_keeps_its_own_time(redis):
    """An answer with only some headers moves on only the scopes it has: the others' usage,
    from an earlier window, still reads as reset (not as current)."""
    _answer_at(datetime(2026, 12, 9, 10, 29, tzinfo=UTC), LIMITS)
    only_all = {k: v for k, v in LIMITS.items() if not k.startswith("X-ReadRateLimit")}
    _answer_at(datetime(2026, 12, 9, 10, 31, tzinfo=UTC), only_all)
    # A limit without its usage (or the reverse) isn't an answer for that scope either.
    _answer_at(
        datetime(2026, 12, 9, 10, 32, tzinfo=UTC),
        {"X-ReadRateLimit-Limit": "100,1000"},
    )
    now = {
        (r.scope, r.window): r.used
        for r in rate_limits(redis, datetime(2026, 12, 9, 10, 33, tzinfo=UTC))
    }
    assert now == {
        ("all", "15m"): 31,  # answered at 10:31, this window
        ("all", "daily"): 412,
        ("read", "15m"): 0,  # last answered at 10:29, the window before
        ("read", "daily"): 300,
    }


def test_recording_never_breaks_the_call(monkeypatch):
    def down():
        raise ConnectionError("redis is down")

    monkeypatch.setattr(strava_metrics, "_redis", down)
    assert _client(200, LIMITS).get_athlete().id == 1

    broken = requests.Response()  # no request, no status
    strava_metrics.record_response(broken)


def test_the_hooks_redis_gives_up_quickly(monkeypatch):
    """Its own client, with timeouts: a hung Redis can't hold up the Strava call it counts.
    And a Redis that isn't there at all costs the call nothing but the count."""
    strava_metrics._redis.cache_clear()
    try:
        kwargs = strava_metrics._redis().connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == strava_metrics.REDIS_TIMEOUT_S
        assert kwargs["socket_connect_timeout"] == strava_metrics.REDIS_TIMEOUT_S
    finally:
        strava_metrics._redis.cache_clear()

    import redis as redis_lib

    nowhere = redis_lib.Redis(port=1, socket_timeout=0.5, socket_connect_timeout=0.5)
    monkeypatch.setattr(strava_metrics, "_redis", lambda: nowhere)
    with pytest.raises(exc.Fault, match="429"):  # Strava's answer, not Redis's error
        _client(429, LIMITS).get_activity(1)
