"""Counters kept in Redis, which the worker (and the API, for what both do) adds to.

The worker never loads prometheus_client (see app/core/metrics.py), so what happens in jobs
is counted here instead: one Redis hash, a field per counter and labels, added to with
HINCRBY. The API's /metrics reads them all at each scrape and serves them as Prometheus
counters (`read`). If Redis loses them, they start again from 0, which Prometheus treats as
a counter reset (rate() and increase() handle it). Work that both processes do (calling
Strava) counts here from the API too, so the two add up in one place.

Each count carries the `component` label of the process that made it: "worker" once the
worker's entry point calls `set_component("worker")`, "api" otherwise.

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
API = "api"
WORKER = "worker"
# Which process this is (see the module docstring). Counts stored by 0.20.0 have no
# component: only the worker wrote them, so they're read as "worker".
_component = API


def set_component(component: str) -> None:
    """Mark this process (the worker's entry point calls it with "worker")."""
    global _component
    _component = component


@dataclass(frozen=True)
class Counter:
    name: str  # Prometheus adds _total
    help: str
    labels: tuple[str, ...]  # besides `component`, which every count has


# Follow-up jobs, one counter per thing they do (each with its own results). Every run
# counts, retries included.
DETAILS_FETCHES = Counter(
    "details_fetches",
    "Full details job runs, by result; retries count again",
    ("result",),
)
GEAR_FETCHES = Counter(
    "gear_fetches",
    "Gear job runs (one gear fetched from Strava after a webhook event, an edit that moved an "
    "activity between gear, or a refresh asked for), by result; retries count again",
    ("result",),
)
CONDITIONS_LOOKUPS = Counter(
    "conditions_lookups",
    "Weather and air quality lookup job runs, by kind (weather: NWS, air_quality: AirNow, "
    "open_meteo_weather, open_meteo_air_quality) and result; retries count again",
    ("kind", "result"),
)
AIR_QUALITY_HISTORY = Counter(
    "air_quality_history_lookups",
    'Older activities\' air quality lookups (AIRNOW_HISTORY) that "Look up missing" found, by '
    "result (queued, deferred: AIRNOW_HISTORY_PER_HOUR used up this hour, left for a later "
    "press)",
    ("result",),
)
OPEN_METEO_HISTORY = Counter(
    "open_meteo_history_lookups",
    'Older activities\' Open-Meteo lookups (OPEN_METEO_HISTORY) that "Look up missing" found, '
    "weather and air quality each, by result (queued, deferred: OPEN_METEO_HISTORY_PER_HOUR "
    "used up this hour, left for a later press)",
    ("result",),
)
WEBHOOK_DELIVERIES = Counter(
    "webhook_deliveries",
    "Users' outbound webhook delivery job runs, by result (failed: the receiver answered "
    "with an error); retries count again",
    ("result",),
)
PUSH_NOTIFICATIONS = Counter(
    "push_notifications",
    "Push notification job runs (new activities, and tests from the app or Admin), by result "
    "(auth_failed: Apple refused the APNs key; unavailable: APNs couldn't be reached, retried); "
    "retries count again",
    ("result",),
)
STRETCH_REMINDERS = Counter(
    "stretch_reminders",
    "Post-run stretch reminder job runs, by result (waiting: handed over to wait for the run's "
    "details; stretched: there was a stretch by then; "
    "too_late: its window had passed; auth_failed: Apple refused the APNs key; unavailable: "
    "APNs couldn't be reached, retried); retries count again",
    ("result",),
)
SYNC_DONE_NOTIFICATIONS = Counter(
    "sync_done_notifications",
    "Notifications that a Strava sync the user started finished, job runs by result (gone: "
    "Strava unlinked meanwhile; auth_failed: Apple refused the APNs key; unavailable: APNs "
    "couldn't be reached, retried); retries count again",
    ("result",),
)
CHECK_IN_REMINDERS = Counter(
    "check_in_reminders",
    "Injury check-in reminder job runs, by result (checked_in: no current injury without a "
    "check-in that day by then; already_sent: another job sent one that day; too_late: the day "
    "was over; auth_failed: Apple refused the APNs key; unavailable: APNs couldn't be reached, "
    "retried); retries count again",
    ("result",),
)
APNS_CHECKS = Counter(
    "apns_checks",
    "Checks that Apple takes the APNs key (Admin > Push notifications), by result (accepted, "
    "auth_failed: the key refused, refused: the notification refused, unavailable: APNs "
    "couldn't be reached)",
    ("result",),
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
    "changed meanwhile, revoked: Strava confirmed our access was revoked, so the account was "
    "unlinked and its Strava data deleted, error: raised and retried); retries count again",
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
ACTIVITIES_REMOVED = Counter(
    "activities_removed",
    "Stored activities deleted because Strava no longer has them (deleted, or made private "
    "there), by what found it (sync: a check of what a sync didn't list; webhook)",
    ("by",),
)
NIGHTLY_SYNCS_STARTED = Counter(
    "strava_nightly_syncs_started",
    "Nightly full syncs of every linked account queued (one a night, only while "
    "STRAVA_NIGHTLY_SYNCS is on and the Strava webhook off)",
    (),
)
DELETIONS_PURGED = Counter(
    "deletions_purged",
    "Deletion records (for GET /changes) cleared by the worker once over 30 days old",
    (),
)
STRAVA_RESPONSES = Counter(
    "strava_responses",
    "Responses from Strava's API, by status code, endpoint (ids replaced by {id}) and what "
    "made the call (caller)",
    ("status", "endpoint", "caller"),
)
STRAVA_RATE_LIMITED = Counter(
    "strava_rate_limited",
    "Strava answers of 429 (a rate limit used up), by what made the call; also in "
    "strava_responses_total, but here every caller starts at 0 for alerts",
    ("caller",),
)

COUNTERS = (
    DETAILS_FETCHES,
    GEAR_FETCHES,
    CONDITIONS_LOOKUPS,
    AIR_QUALITY_HISTORY,
    OPEN_METEO_HISTORY,
    WEBHOOK_DELIVERIES,
    PUSH_NOTIFICATIONS,
    STRETCH_REMINDERS,
    SYNC_DONE_NOTIFICATIONS,
    CHECK_IN_REMINDERS,
    APNS_CHECKS,
    DETAILS_QUEUED,
    DETAILS_NO_SLOT,
    TRICKLE_STARTED,
    STRAVA_SYNCS,
    STRAVA_EVENTS,
    ACTIVITIES_NEW,
    ACTIVITIES_REMOVED,
    NIGHTLY_SYNCS_STARTED,
    DELETIONS_PURGED,
    STRAVA_RESPONSES,
    STRAVA_RATE_LIMITED,
)
# What calls Strava (the `caller` label), by the process that does it; anything else is
# "other". Set with strava.calls_strava_as.
STRAVA_CALLERS = {
    API: ("link", "unlink", "rename", "edit", "on_demand", "other"),
    WORKER: ("sync", "event", "details", "gear", "other"),
}
# Strava's endpoints we call (the `endpoint` label); any other path is "other".
STRAVA_ENDPOINTS = (
    "/athlete",
    "/athlete/activities",
    "/activities/{id}",
    "/gear/{id}",
    "/oauth/token",
    "/oauth/deauthorize",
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
        "deferred",
        "error",
    ),
    "gear": (
        "fetched",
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
    "open_meteo_weather": ("stored", "none", "skipped", "error"),
    "open_meteo_air_quality": ("stored", "none", "skipped", "error"),
    "webhook": ("sent", "failed", "gone", "inactive", "off", "paused", "error"),
    "push": (
        "sent",
        "nothing_missing",
        "not_eligible",
        "no_device",
        "old_app",
        "off",
        "inactive",
        "gone",
        "unregistered",
        "refused",
        "auth_failed",
        "unavailable",
        "error",
    ),
}
# A test notification can end in fewer ways, nearly all of them push's; a sample (#58) can
# also find no activity of its sport (`no_activity`) or nothing to offer (`not_eligible`).
FOLLOWUP_RESULTS["push_test"] = (
    *(r for r in FOLLOWUP_RESULTS["push"] if r not in ("nothing_missing", "inactive", "gone")),
    "no_activity",
)
FOLLOWUP_RESULTS["stretch"] = (
    "sent",
    "waiting",
    "stretched",
    "too_late",
    "not_eligible",
    "no_device",
    "old_app",
    "off",
    "inactive",
    "gone",
    "unregistered",
    "refused",
    "auth_failed",
    "unavailable",
    "error",
)
FOLLOWUP_RESULTS["sync_done"] = (
    "sent",
    "no_device",
    "old_app",
    "off",
    "inactive",
    "gone",
    "unregistered",
    "refused",
    "auth_failed",
    "unavailable",
    "error",
)
FOLLOWUP_RESULTS["check_in"] = (
    "sent",
    "checked_in",
    "already_sent",
    "too_late",
    "no_device",
    "old_app",
    "off",
    "inactive",
    "unregistered",
    "refused",
    "auth_failed",
    "unavailable",
    "error",
)
FOLLOWUP_RESULTS["apns_check"] = (
    "accepted",
    "auth_failed",
    "refused",
    "off",
    "unavailable",
    "error",
)
# Each follow-up kind's counter, and its labels besides `result`.
FOLLOWUP_COUNTERS: dict[str, tuple[Counter, dict[str, str]]] = {
    "details": (DETAILS_FETCHES, {}),
    "gear": (GEAR_FETCHES, {}),
    "weather": (CONDITIONS_LOOKUPS, {"kind": "weather"}),
    "air_quality": (CONDITIONS_LOOKUPS, {"kind": "air_quality"}),
    "open_meteo_weather": (CONDITIONS_LOOKUPS, {"kind": "open_meteo_weather"}),
    "open_meteo_air_quality": (CONDITIONS_LOOKUPS, {"kind": "open_meteo_air_quality"}),
    "webhook": (WEBHOOK_DELIVERIES, {}),
    "push": (PUSH_NOTIFICATIONS, {}),
    "push_test": (PUSH_NOTIFICATIONS, {}),
    "stretch": (STRETCH_REMINDERS, {}),
    "sync_done": (SYNC_DONE_NOTIFICATIONS, {}),
    "check_in": (CHECK_IN_REMINDERS, {}),
    "apns_check": (APNS_CHECKS, {}),
}


def _worker(label_sets: list[dict[str, str]]) -> list[dict[str, str]]:
    return [{"component": WORKER, **labels} for labels in label_sets]


# Every series reported at 0 before it's counted, so alerts on increase() work from the start:
# full label sets, `component` included. strava_responses_total is the exception: its status,
# endpoint and caller combinations appear as they happen (alert on strava_rate_limited_total).
KNOWN: dict[str, list[dict[str, str]]] = {
    counter.name: _worker(
        [
            dict(labels)
            for labels in dict.fromkeys(  # each once (push and push_test share theirs)
                tuple(sorted({**labels, "result": r}.items()))
                for kind, (c, labels) in FOLLOWUP_COUNTERS.items()
                if c is counter
                for r in FOLLOWUP_RESULTS[kind]
            )
        ]
    )
    for counter in (
        DETAILS_FETCHES,
        GEAR_FETCHES,
        CONDITIONS_LOOKUPS,
        WEBHOOK_DELIVERIES,
        PUSH_NOTIFICATIONS,
        STRETCH_REMINDERS,
        SYNC_DONE_NOTIFICATIONS,
        CHECK_IN_REMINDERS,
        APNS_CHECKS,
    )
} | {
    DETAILS_QUEUED.name: _worker([{"by": "backfill"}, {"by": "trickle"}]),
    DETAILS_NO_SLOT.name: _worker([{"by": "backfill"}, {"by": "trickle"}]),
    TRICKLE_STARTED.name: _worker([{}]),
    AIR_QUALITY_HISTORY.name: _worker([{"result": "queued"}, {"result": "deferred"}]),
    OPEN_METEO_HISTORY.name: _worker([{"result": "queued"}, {"result": "deferred"}]),
    STRAVA_SYNCS.name: _worker(
        [
            {"kind": k, "result": r}
            for k in ("full", "incremental")
            for r in ("done", "aborted", "revoked", "error")
        ]
    ),
    STRAVA_EVENTS.name: _worker(
        [
            {"object_type": o, "aspect": a, "result": r}
            for o, aspects in (("activity", EVENT_ASPECTS), ("athlete", ("update",)))
            for a in aspects
            for r in ("handled", "error")
        ]
    ),
    ACTIVITIES_NEW.name: _worker([{}]),
    ACTIVITIES_REMOVED.name: _worker([{"by": "sync"}, {"by": "webhook"}]),
    DELETIONS_PURGED.name: _worker([{}]),
    NIGHTLY_SYNCS_STARTED.name: _worker([{}]),
    STRAVA_RESPONSES.name: [],
    STRAVA_RATE_LIMITED.name: [
        {"component": component, "caller": caller}
        for component, callers in STRAVA_CALLERS.items()
        for caller in callers
    ],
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
        redis.hincrby(COUNTERS_KEY, _field(counter, {"component": _component, **labels}), n)
    except RedisError as e:
        log.warning("counters.add_failed", counter=counter.name, error=type(e).__name__)


@dataclass(frozen=True)
class Sample:
    counter: Counter
    component: str
    labels: dict[str, str]  # the counter's own, without component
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
    component = labels.pop("component", WORKER)  # none: stored by 0.20.0, the worker
    if component not in (API, WORKER):
        raise ValueError(f"not a component: {component!r}")
    counter = by_name.get(name)
    if counter is None or set(labels) != set(counter.labels):
        return None
    return Sample(counter, component, labels, total)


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
    samples: dict[tuple[str, str, tuple[tuple[str, str], ...]], Sample] = {}
    unreadable = 0
    for field, value in found.items():
        try:
            sample = _parse(field, value, by_name)
        except ValueError:
            unreadable += 1
            log.warning("counters.unreadable", key=COUNTERS_KEY, field=field[:200])
            continue
        if sample is not None:
            # A 0.20.0 field (no component) and today's for the same series add up.
            key = (sample.counter.name, sample.component, tuple(sorted(sample.labels.items())))
            if key in samples:
                sample = Sample(
                    sample.counter,
                    sample.component,
                    sample.labels,
                    samples[key].value + sample.value,
                )
            samples[key] = sample
    return Values(list(samples.values()), unreadable)


def label_values(samples: Iterable[Sample], counter: Counter) -> list[tuple[list[str], int]]:
    """A counter's samples as label values (component first, then its own in order), for
    prometheus_client."""
    return [
        ([s.component, *(s.labels.get(k, "") for k in counter.labels)], s.value)
        for s in samples
        if s.counter is counter
    ]


def add_followup(redis: Redis, kind: str, result: str) -> None:
    """Count a follow-up job's run (kind: a key of FOLLOWUP_COUNTERS) in its own counter."""
    counter, labels = FOLLOWUP_COUNTERS[kind]
    add(redis, counter, 1, result=result, **labels)
