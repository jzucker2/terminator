"""Counters the worker adds to in Redis, which the API's /metrics serves (app/core/counters.py)."""

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core import counters


def count(redis, counter: counters.Counter, component: str | None = None, **labels: str) -> int:
    """A counter's current value for these labels (0 if never counted), summed over the
    components that counted it unless one is given."""
    return sum(
        s.value
        for s in counters.read(redis).samples
        if s.counter is counter
        and s.labels == labels
        and (component is None or s.component == component)
    )


def test_counts_add_up_by_labels():
    redis = fakeredis.FakeRedis()
    counters.add(redis, counters.DETAILS_FETCHES, result="fetched")
    counters.add(redis, counters.DETAILS_FETCHES, 2, result="fetched")
    counters.add(redis, counters.CONDITIONS_LOOKUPS, kind="weather", result="stored")
    counters.add(redis, counters.TRICKLE_STARTED)
    counters.add(redis, counters.DETAILS_QUEUED, 0, by="trickle")  # nothing to add
    assert count(redis, counters.DETAILS_FETCHES, result="fetched") == 3
    assert count(redis, counters.CONDITIONS_LOOKUPS, kind="weather", result="stored") == 1
    assert count(redis, counters.TRICKLE_STARTED) == 1
    assert not redis.hexists(counters.COUNTERS_KEY, 'details_queued{"by":"trickle"}')


def test_known_labels_are_read_as_zero_before_anything_happens():
    samples = counters.read(fakeredis.FakeRedis()).samples
    seen = {
        (s.counter.name, tuple(sorted({"component": s.component, **s.labels}.items())))
        for s in samples
    }
    for name, label_sets in counters.KNOWN.items():
        for labels in label_sets:
            assert (name, tuple(sorted(labels.items()))) in seen
    assert all(s.value == 0 for s in samples)
    assert {c.name for c in counters.COUNTERS} == set(counters.KNOWN)


def test_known_labels_match_each_counters_labels():
    by_name = {c.name: c for c in counters.COUNTERS}
    for name, label_sets in counters.KNOWN.items():
        for labels in label_sets:
            assert set(labels) == {"component", *by_name[name].labels}, name
            assert labels["component"] in (counters.API, counters.WORKER), name


def test_labels_must_be_the_counters_own():
    with pytest.raises(ValueError, match="takes labels"):
        counters.add(fakeredis.FakeRedis(), counters.CONDITIONS_LOOKUPS, kind="weather")


def test_a_redis_failure_never_breaks_the_work_being_counted():
    class Down:
        def hincrby(self, *args):
            raise RedisConnectionError("down")

    counters.add(Down(), counters.TRICKLE_STARTED)  # type: ignore[arg-type]


def test_an_old_releases_counter_isnt_served():
    redis = fakeredis.FakeRedis()
    redis.hset(counters.COUNTERS_KEY, 'gone_counter{"x":"y"}', 5)
    redis.hset(counters.COUNTERS_KEY, 'followups{"kind":"details"}', 5)  # its labels changed
    values = counters.read(redis)
    assert all(s.counter.name != "gone_counter" for s in values.samples)
    assert {"kind": "details"} not in [s.labels for s in values.samples]
    assert values.unreadable == 0  # not corrupt, just old


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("followups{not json", "1"),  # labels aren't JSON
        ("followups", "1"),  # no labels at all
        ('followups["kind"]', "1"),  # labels not an object
        ('followups{"kind":1,"result":"x"}', "1"),  # a label that isn't a string
        ('followups{"kind":"details","result":"fetched"}', "lots"),  # not a number
        ('followups{"kind":"details","result":"fetched"}', "-3"),  # counters never go down
        ('strava_syncs{"component":"x","kind":"full","result":"done"}', "1"),  # no such process
    ],
)
def test_a_bad_field_is_skipped_and_counted_not_fatal(field, value):
    redis = fakeredis.FakeRedis()
    counters.add(redis, counters.TRICKLE_STARTED)
    redis.hset(counters.COUNTERS_KEY, field, value)
    values = counters.read(redis)
    assert values.unreadable == 1
    assert count(redis, counters.TRICKLE_STARTED) == 1  # the rest are still read


def test_counts_from_0_20_0_read_as_the_workers_and_add_up(in_worker):
    """0.20.0 stored fields without a component (only the worker counted then). Its
    followups counter was split in 0.21.0: those fields are an old release's, skipped
    without counting as unreadable."""
    redis = fakeredis.FakeRedis()
    redis.hset(counters.COUNTERS_KEY, 'strava_syncs{"kind":"full","result":"done"}', 4)
    redis.hset(counters.COUNTERS_KEY, 'followups{"kind":"weather","result":"stored"}', 7)
    counters.add(redis, counters.STRAVA_SYNCS, kind="full", result="done")
    labels = {"kind": "full", "result": "done"}
    assert count(redis, counters.STRAVA_SYNCS, component="worker", **labels) == 5
    values = counters.read(redis)
    samples = [
        s for s in values.samples if s.counter is counters.STRAVA_SYNCS and s.labels == labels
    ]
    assert len(samples) == 1
    assert values.unreadable == 0
    assert count(redis, counters.CONDITIONS_LOOKUPS, kind="weather", result="stored") == 0


def test_each_count_carries_its_process(monkeypatch):
    redis = fakeredis.FakeRedis()
    counters.add(redis, counters.STRAVA_RATE_LIMITED, caller="other")
    monkeypatch.setattr(counters, "_component", counters.WORKER)
    counters.add(redis, counters.STRAVA_RATE_LIMITED, 2, caller="other")
    assert count(redis, counters.STRAVA_RATE_LIMITED, component="api", caller="other") == 1
    assert count(redis, counters.STRAVA_RATE_LIMITED, component="worker", caller="other") == 2
