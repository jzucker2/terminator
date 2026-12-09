"""RQ job functions. Each job opens its own sync DB session.

Jobs take only primitive arguments so payloads stay small and stable.
"""

import uuid
from typing import Any

import structlog
from rq import RateLimit, Retry

from app.core import counters
from app.core.config import get_settings
from app.core.db import sync_session
from app.services import strava
from app.worker import followups

log = structlog.get_logger(__name__)


def strava_sync_key(user_id: uuid.UUID | str) -> str:
    """Redis key that allows one queued or running Strava sync per user."""
    return f"strava:sync:{user_id}"


def strava_sync_limit() -> RateLimit:
    """How many Strava syncs may be queued or running at once, across all users."""
    return RateLimit("strava-sync", get_settings().strava_sync_concurrency)


# A failed or abandoned sync (a deploy killed the worker, Strava answered 5xx or 429) runs again
# after these waits; 15 minutes is Strava's short rate-limit window. Full syncs resume where
# they stopped (see strava.sync_activities), so a retry doesn't page through Strava again.
SYNC_RETRY = Retry(max=3, interval=[60, 15 * 60, 60 * 60])
# Webhook events are one activity each: retried like syncs.
WEBHOOK_RETRY = Retry(max=3, interval=[60, 15 * 60, 60 * 60])


def sync_strava_activities(user_id: str, full: bool = False) -> dict[str, Any]:
    redis = followups.counter_redis()
    kind = "full" if full else "incremental"
    try:
        with sync_session() as session:
            # A sync is full until one has completed, even when not asked for: decided here
            # as sync_activities decides it, so aborted and failed ones are labelled right.
            account = strava.get_account(session, uuid.UUID(user_id))
            kind = "full" if strava.is_full_sync(account, full) else "incremental"
            result = strava.sync_activities(
                session, uuid.UUID(user_id), full=full, on_new=followups.new_activities
            )
    except Exception:
        counters.add(redis, counters.STRAVA_SYNCS, kind=kind, result="error")
        raise
    outcome = "aborted" if "aborted" in result else "done"
    counters.add(redis, counters.STRAVA_SYNCS, kind=kind, result=outcome)
    return result


def handle_strava_event(event: dict[str, Any]) -> dict[str, Any]:
    """Process one Strava webhook event (only used when the webhook is enabled)."""
    object_type = event.get("object_type")
    aspect = event.get("aspect_type")
    owner_id = int(event["owner_id"])
    object_id = int(event["object_id"])
    redis = followups.counter_redis()
    obj = str(object_type) if object_type in counters.EVENT_OBJECTS else "other"
    asp = str(aspect) if aspect in counters.EVENT_ASPECTS else "other"
    try:
        with sync_session() as session:
            if object_type == "activity" and aspect in ("create", "update"):
                strava.sync_one_activity(
                    session, owner_id, object_id, on_new=followups.new_activities
                )
            elif object_type == "activity" and aspect == "delete":
                strava.delete_activity(session, owner_id, object_id)
            elif (
                object_type == "athlete"
                and (event.get("updates") or {}).get("authorized") == "false"
            ):
                strava.unlink_if_revoked(session, owner_id)
    except Exception:
        counters.add(redis, counters.STRAVA_EVENTS, object_type=obj, aspect=asp, result="error")
        raise
    counters.add(redis, counters.STRAVA_EVENTS, object_type=obj, aspect=asp, result="handled")
    log.info("strava.webhook_handled", object_type=object_type, aspect=aspect)
    return {"object_type": object_type, "aspect_type": aspect, "object_id": object_id}


# (source, kind) for each job function, as reported by GET /jobs. Register new jobs here;
# anything missing shows up as source "other" with the function name as its kind.
JOB_KINDS: dict[str, tuple[str, str]] = {
    f"{func.__module__}.{func.__qualname__}": kind
    for func, kind in (
        (sync_strava_activities, ("strava", "strava_sync")),
        (handle_strava_event, ("strava", "strava_webhook")),
        (followups.fetch_weather, ("nws", "weather")),
        (followups.fetch_air_quality, ("airnow", "air_quality")),
        (followups.lookup_missing, ("conditions", "lookup_missing")),
        (followups.send_webhook, ("webhooks", "webhook")),
        (followups.fetch_details, ("strava", "details")),
        (followups.backfill_details, ("strava", "details_backfill")),
        (followups.trickle_details, ("strava", "details_trickle")),
    )
}


def describe(func_name: str | None) -> tuple[str, str]:
    """Return (source, kind) for an RQ job's `func_name`."""
    name = func_name or "unknown"
    return JOB_KINDS.get(name, ("other", name.rsplit(".", 1)[-1]))
