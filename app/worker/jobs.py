"""RQ job functions. Each job opens its own sync DB session.

Jobs take only primitive arguments so payloads stay small and stable.
"""

import uuid
from datetime import datetime
from typing import Any

import structlog
from redis import Redis
from rq import Queue, RateLimit, Retry, get_current_job
from sqlmodel import select

from app.core import counters
from app.core import time as server_time
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaAccount
from app.services import strava
from app.worker import followups
from app.worker.queue import enqueue, enqueue_once, get_queue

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


SYNC_FULL_META = "full"  # job.meta: whether a started sync is a full one


def sync_strava_activities(
    user_id: str, full: bool = False, notify: bool = False
) -> dict[str, Any]:
    """A user's Strava sync (strava.sync_activities). If it fails because Strava refuses our
    access, and Strava confirms the grant was revoked, the account is unlinked and what came
    from Strava deleted (strava.forget_if_revoked), and the sync isn't retried. `notify`: the
    user started it (Integrations' Sync, POST /strava/sync, linking Strava), so once it
    completes it queues a notification saying so (followups.queue_sync_done, if they turned
    it on); never for nightly syncs."""
    redis = followups.counter_redis()
    kind = "full" if full else "incremental"
    job = get_current_job()
    got_everything = full  # across the job's attempts: for GET /jobs/{id} and the notification
    # A sync to announce counts its new activities across its attempts (each batch is stored
    # as it goes, so a retry doesn't see an earlier attempt's as new).
    counting = job.id if notify and job is not None else None

    def on_new(user: uuid.UUID, ids: list[uuid.UUID]) -> None:
        if counting is not None:
            followups.tally_new(get_queue().connection, counting, len(ids))
        followups.new_activities(user, ids)

    try:
        with sync_session() as session:
            # A sync is full until one has completed, even when not asked for: decided here
            # as sync_activities decides it, so aborted and failed ones are labelled right.
            account = strava.get_account(session, uuid.UUID(user_id))
            kind = "full" if strava.is_full_sync(account, full) else "incremental"
            # Full if any attempt was: a retry after a first sync that completed (the worker
            # died before RQ heard) is incremental, but the job got everything.
            earlier = bool(job.meta.get(SYNC_FULL_META)) if job is not None else False
            got_everything = earlier or kind == "full"
            if job is not None:  # for GET /jobs/{id}'s `full` (job_service.sync_full)
                job.meta[SYNC_FULL_META] = got_everything
                job.save_meta()  # type: ignore[no-untyped-call]
            try:
                result = strava.sync_activities(
                    session, uuid.UUID(user_id), full=full, on_new=on_new
                )
            except Exception as error:
                session.rollback()
                if not strava.grant_revoked(error) or not strava.forget_if_revoked(
                    session, uuid.UUID(user_id)
                ):
                    raise
                log.info("strava.sync_found_revoked", user_id=user_id)
                counters.add(redis, counters.STRAVA_SYNCS, kind=kind, result="revoked")
                return {"unlinked": "Strava access was revoked; what came from it is deleted"}
    except Exception:
        counters.add(redis, counters.STRAVA_SYNCS, kind=kind, result="error")
        raise
    outcome = "aborted" if "aborted" in result else "done"
    counters.add(redis, counters.STRAVA_SYNCS, kind=kind, result=outcome)
    if notify and outcome == "done":
        try:
            new = int(result["new"])
            sync_id = counting or f"user-{user_id}"
            if counting is not None:
                new = followups.take_new(get_queue().connection, counting, new)
            followups.queue_sync_done(get_queue(), user_id, sync_id, got_everything, new)
        except Exception:
            # The sync's work is done: a notification that couldn't be queued isn't worth
            # failing it (and syncing again) for.
            log.exception("push.sync_done_not_queued", user_id=user_id)
    if result.get("unlisted"):
        try:
            queue_unlisted_check(get_queue(), user_id)
        except Exception:
            # The sync's work is done and the marks are stored: the next sync queues the check.
            log.exception("strava.unlisted_check_not_queued", user_id=user_id)
    return result


def strava_unlisted_key(user_id: uuid.UUID | str) -> str:
    """Redis key that allows one queued or running unlisted-activity check per user."""
    return f"strava:unlisted:{user_id}"


def queue_unlisted_check(queue: Queue, user_id: uuid.UUID | str) -> bool:
    """Queue a check of the user's unlisted activities (check_unlisted_activities), unless one
    is queued or running already (it gets to what this sync marked too). Returns whether it
    queued one."""
    return enqueue_once(
        queue,
        strava_unlisted_key(user_id),
        check_unlisted_activities,
        str(user_id),
        user_id=user_id,
        retry=SYNC_RETRY,
    ).created


def check_unlisted_activities(user_id: str) -> dict[str, int]:
    """Ask Strava about the activities a sync didn't list (strava.check_unlisted), and delete
    those it confirms are gone. Queued by a sync that marked some, only while
    STRAVA_FORGET_UNLISTED is on (and it checks again when it runs). A rate limit or refused
    token, or activities it couldn't ask about, fail it after storing what it learned; its
    retry carries on with what's left."""
    redis = followups.counter_redis()
    try:
        with sync_session() as session:
            result = strava.check_unlisted(session, uuid.UUID(user_id))
    except Exception as error:
        if removed := getattr(error, "unlisted_removed", 0):  # before it stopped
            counters.add(redis, counters.ACTIVITIES_REMOVED, removed, by="sync")
        raise
    if result["removed"]:
        counters.add(redis, counters.ACTIVITIES_REMOVED, result["removed"], by="sync")
    return result


# Without the Strava webhook, nothing tells us about activities deleted on Strava (its API
# Policy: delete them within 48 hours) or a grant revoked from Strava's side (within 30 days).
# So while it's off and STRAVA_NIGHTLY_SYNCS is on (off by default: it costs Strava quota),
# the first worker maintenance run after NIGHTLY_SYNC_HOUR in the server's
# TIMEZONE queues one `nightly_syncs` job a day (a Redis key per local date, as for the details
# trickle), which queues a full sync of every linked account: with STRAVA_FORGET_UNLISTED each
# marks what Strava no longer lists (and a deletion check deletes what Strava confirms is
# gone), and with STRAVA_UNLINK_IF_REVOKED finds a revoked grant.
NIGHTLY_SYNC_HOUR = 2


def nightly_sync_key(day: str) -> str:
    return f"strava:nightly-sync:{day}"


def maybe_start_nightly_syncs(queue: Queue, now: datetime | None = None) -> bool:
    """From worker maintenance: queue today's nightly syncs, if STRAVA_NIGHTLY_SYNCS is on,
    the Strava webhook is off, it's past NIGHTLY_SYNC_HOUR, and they haven't been queued yet
    today. Returns whether it queued them. Cheap when there's nothing to do (one Redis read)."""
    if not get_settings().nightly_syncs_run:
        return False
    local = (now or server_time.now()).astimezone(get_settings().timezone)
    if local.hour < NIGHTLY_SYNC_HOUR:
        return False
    day = local.date().isoformat()
    key = nightly_sync_key(day)
    redis: Redis = queue.connection
    if redis.exists(key):
        return False
    if not redis.set(key, "1", nx=True, ex=3 * 86400):  # another worker just did
        return False
    try:
        enqueue(queue, nightly_syncs, day, retry=SYNC_RETRY)
    except Exception:
        redis.delete(key)  # not queued: the next maintenance run tries again
        raise
    counters.add(redis, counters.NIGHTLY_SYNCS_STARTED)
    log.info("strava.nightly_syncs_started", day=day)
    return True


def nightly_syncs(day: str | None = None) -> dict[str, int]:
    """Queue a full sync of every linked account (deactivated users' too: what Strava deleted
    must go from theirs as well), each under its user's sync claim and the syncs' rate limit,
    like a sync from the Integrations page. A user whose sync is already queued or running is
    left to it. Safe to run again: the claims keep it to one sync each."""
    with sync_session() as session:
        users = list(session.exec(select(StravaAccount.user_id)).all())
    queue = get_queue()
    queued = 0
    for user_id in users:
        got = enqueue_once(
            queue,
            strava_sync_key(user_id),
            sync_strava_activities,
            str(user_id),
            True,
            user_id=user_id,
            rate_limit=strava_sync_limit(),
            retry=SYNC_RETRY,
        )
        queued += got.created
    log.info("strava.nightly_syncs_queued", day=day, queued=queued, accounts=len(users))
    return {"queued": queued, "already_running": len(users) - queued}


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
                    session,
                    owner_id,
                    object_id,
                    on_new=followups.new_activities,
                    on_gear=followups.queue_gear,
                )
            elif object_type == "activity" and aspect == "delete":
                if strava.delete_activity(session, owner_id, object_id):
                    counters.add(redis, counters.ACTIVITIES_REMOVED, by="webhook")
            elif (
                object_type == "athlete"
                and (event.get("updates") or {}).get("authorized") == "false"
            ):
                strava.unlink_if_revoked(session, owner_id)
            strava.note_event(session, owner_id)  # unlinked: no row, nothing noted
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
        (nightly_syncs, ("strava", "strava_nightly_syncs")),
        (check_unlisted_activities, ("strava", "strava_unlisted")),
        (handle_strava_event, ("strava", "strava_webhook")),
        (followups.fetch_weather, ("nws", "weather")),
        (followups.fetch_air_quality, ("airnow", "air_quality")),
        (followups.fetch_open_meteo_weather, ("open_meteo", "open_meteo_weather")),
        (followups.fetch_open_meteo_air_quality, ("open_meteo", "open_meteo_air_quality")),
        (followups.lookup_missing, ("conditions", "lookup_missing")),
        (followups.send_webhook, ("webhooks", "webhook")),
        (followups.send_push, ("apns", "push")),
        (followups.send_test_push, ("apns", "push_test")),
        (followups.send_stretch_reminder, ("apns", "stretch_reminder")),
        (followups.send_sync_done, ("apns", "sync_done")),
        (followups.queue_check_in_reminders, ("apns", "check_in_reminders")),
        (followups.send_check_in_reminder, ("apns", "check_in_reminder")),
        (followups.check_apns, ("apns", "apns_check")),
        (followups.fetch_details, ("strava", "details")),
        (followups.fetch_gear, ("strava", "gear")),
        (followups.backfill_details, ("strava", "details_backfill")),
        (followups.trickle_details, ("strava", "details_trickle")),
    )
}


def describe(func_name: str | None) -> tuple[str, str]:
    """Return (source, kind) for an RQ job's `func_name`."""
    name = func_name or "unknown"
    return JOB_KINDS.get(name, ("other", name.rsplit(".", 1)[-1]))
