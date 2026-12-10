"""Counters the worker (and anything else without /metrics) adds to, kept in Redis.

The worker never loads prometheus_client (see app/core/metrics.py), so what happens in jobs
is counted here instead: one Redis hash, a field per counter and labels, added to with
HINCRBY. The API's /metrics reads them all at each scrape and serves them as Prometheus
counters (`read`). If Redis loses them, they start again from 0, which Prometheus treats as
a counter reset (rate() and increase() handle it).

Labels must come from a small fixed set (results, kinds), never ids, names or error text:
every distinct set is a time series kept forever. List a counter's expected labels in
`KNOWN`, so it's reported at 0 before anything happens and alerts work from the start.

Counting must never break the work it counts: `add` logs and carries on if Redis fails.
Nor may a bad field break /metrics: `read` skips one it can't parse (logged, and counted in
the terminator_counters_unreadable gauge); remove it with `HDEL metrics:counters <field>`.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass

import structlog
from redis import Redis
from redis.exceptions import RedisError

log = structlog.get_logger(__name__)

COUNTERS_KEY = "metrics:counters"


@dataclass(frozen=True)
class Counter:
    name: str  # Prometheus adds _total
    help: str
    labels: tuple[str, ...]


FOLLOWUPS = Counter(
    "followups",
    "Follow-up job runs (full details, weather, air quality, webhook deliveries) by kind and "
    "result; retries count again",
    ("kind", "result"),
)
DETAILS_QUEUED = Counter(
    "details_queued",
    "Full details jobs queued by backfills and the nightly trickle, by which (backfill, trickle)",
    ("by",),
)
DETAILS_NO_SLOT = Counter(
    "details_no_slot",
    "Activities a backfill or the trickle chose but couldn't queue: STRAVA_DETAILS_PER_DAY "
    "used up for the days ahead",
    ("by",),
)
TRICKLE_STARTED = Counter(
    "details_trickle_started", "Nightly full details trickles queued (one a night)", ()
)

STRAVA_SYNCS = Counter(
    "strava_syncs",
    "Strava sync job runs, by kind (full, incremental) and result (done, aborted: the link "
    "changed meanwhile, error: raised and retried); retries count again",
    ("kind", "result"),
)
STRAVA_EVENTS = Counter(
    "strava_events",
    "Strava webhook events processed, by object type, aspect and result (handled, error)",
    ("object_type", "aspect", "result"),
)
ACTIVITIES_NEW = Counter(
    "activities_new", "New activities stored, from syncs and Strava webhook events", ()
)

COUNTERS = (
    FOLLOWUPS,
    DETAILS_QUEUED,
    DETAILS_NO_SLOT,
    TRICKLE_STARTED,
    STRAVA_SYNCS,
    STRAVA_EVENTS,
    ACTIVITIES_NEW,
)
# A Strava webhook event's object types and aspects; anything else is counted as "other".
EVENT_OBJECTS = ("activity", "athlete")
EVENT_ASPECTS = ("create", "update", "delete")

# Results each follow-up kind returns (or raises as), reported at 0 from the start.
FOLLOWUP_RESULTS: dict[str, tuple[str, ...]] = {
    "details": (
        "fetched",
        "had_details",
        "gone",
        "inactive",
        "not_linked",
        "revoked",
        "rate_limited",
        "paused",
        "error",
    ),
    "weather": ("stored", "none", "skipped", "error"),
    "air_quality": ("stored", "none", "skipped", "error"),
    "webhook": ("sent", "failed", "gone", "inactive", "off", "paused", "error"),
}
KNOWN: dict[str, list[dict[str, str]]] = {
    FOLLOWUPS.name: [
        {"kind": k, "result": r} for k, results in FOLLOWUP_RESULTS.items() for r in results
    ],
    DETAILS_QUEUED.name: [{"by": "backfill"}, {"by": "trickle"}],
    DETAILS_NO_SLOT.name: [{"by": "backfill"}, {"by": "trickle"}],
    TRICKLE_STARTED.name: [{}],
    STRAVA_SYNCS.name: [
        {"kind": k, "result": r}
        for k in ("full", "incremental")
        for r in ("done", "aborted", "error")
    ],
    STRAVA_EVENTS.name: [
        {"object_type": o, "aspect": a, "result": r}
        for o, aspects in (("activity", EVENT_ASPECTS), ("athlete", ("update",)))
        for a in aspects
        for r in ("handled", "error")
    ],
    ACTIVITIES_NEW.name: [{}],
}


def _field(counter: Counter, labels: dict[str, str]) -> str:
    return counter.name + json.dumps(labels, sort_keys=True, separators=(",", ":"))


def add(redis: Redis, counter: Counter, n: int = 1, **labels: str) -> None:
    """Add `n` to a counter. Never raises: a count lost to a Redis error isn't worth a job."""
    if n <= 0:
        return
    if set(labels) != set(counter.labels):
        raise ValueError(f"{counter.name} takes labels {counter.labels}, not {sorted(labels)}")
    try:
        redis.hincrby(COUNTERS_KEY, _field(counter, labels), n)
    except RedisError as e:
        log.warning("counters.add_failed", counter=counter.name, error=type(e).__name__)


@dataclass(frozen=True)
class Sample:
    counter: Counter
    labels: dict[str, str]
    value: int


@dataclass(frozen=True)
class Values:
    samples: list[Sample]
    # Fields of the hash that couldn't be read (not `name{json labels}` with a whole-number
    # value): skipped, logged, and reported as the terminator_counters_unreadable gauge.
    unreadable: int


def _parse(field: str, value: bytes | str, by_name: dict[str, Counter]) -> Sample | None:
    """One field of the hash as a Sample, or None for an old release's counter (one that's
    gone, or whose labels changed). Raises ValueError if it's malformed."""
    name, brace, rest = field.partition("{")
    labels = json.loads(brace + rest)  # JSONDecodeError is a ValueError
    total = int(value)
    if (
        not brace
        or not isinstance(labels, dict)
        or not all(isinstance(v, str) for v in labels.values())
        or total < 0
    ):
        raise ValueError("not name{json labels} with a whole number")
    counter = by_name.get(name)
    if counter is None or set(labels) != set(counter.labels):
        return None
    return Sample(counter, labels, total)


def read(redis: Redis) -> Values:
    """Every counter's current values, with the KNOWN labels at 0 if never counted. A field
    that can't be read is skipped, so one bad field can't take every count off /metrics; it's
    logged and counted in `unreadable`. Raises RedisError if Redis can't be read."""
    by_name = {c.name: c for c in COUNTERS}
    found: dict[str, bytes | str] = {
        _field(by_name[name], labels): "0" for name, sets in KNOWN.items() for labels in sets
    }
    for raw, n in redis.hgetall(COUNTERS_KEY).items():
        found[raw.decode(errors="replace") if isinstance(raw, bytes) else raw] = n
    samples, unreadable = [], 0
    for field, value in found.items():
        try:
            sample = _parse(field, value, by_name)
        except ValueError:
            unreadable += 1
            log.warning("counters.unreadable", key=COUNTERS_KEY, field=field[:200])
            continue
        if sample is not None:
            samples.append(sample)
    return Values(samples, unreadable)


def label_values(samples: Iterable[Sample], counter: Counter) -> list[tuple[list[str], int]]:
    """A counter's samples as label values in its label order, for prometheus_client."""
    return [
        ([s.labels.get(k, "") for k in counter.labels], s.value)
        for s in samples
        if s.counter is counter
    ]
