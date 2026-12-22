"""Strava integration built on stravalib.

stravalib is synchronous (requests), so everything here is sync. The API calls
these helpers through a threadpool; the RQ worker calls them directly.
"""

import re
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import requests
import structlog
from pydantic import ValidationError
from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, delete, func, select, update
from stravalib import Client, exc
from stravalib.model import DetailedActivity, SummaryActivity, SummaryAthlete
from stravalib.strava_model import DetailedGear, SportType

from app.core import time as server_time
from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import decrypt, encrypt
from app.core.version import get_version
from app.models import StravaAccount, StravaActivity, StravaBestEffort, StravaGear, User
from app.models.strava import gear_kind
from app.models.user import NOTIFIED_AT_COLUMNS
from app.services import locks
from app.services.sports import sport_types_for
from app.services.strava_metrics import calls_strava_as, record_response

log = structlog.get_logger(__name__)

# Refresh a little early so a token never expires mid-sync.
REFRESH_MARGIN = timedelta(minutes=5)
# Incremental syncs re-scan this far back from the last completed sync, to pick up
# edits and activities uploaded late (e.g. a watch synced days after the workout).
INCREMENTAL_OVERLAP = timedelta(days=7)
# An unfinished full sync resumes only if it began this recently: long enough for its retries
# (about 1¼ hours) and a next sync the same day. An older place is dropped and the full sync
# starts over, so a `full=true` asked for later really re-reads everything.
RESUME_WITHIN = timedelta(days=1)


def new_client(access_token: str | None = None) -> Client:
    # No rate limiter: stravalib's sleeps inside the request once Strava's limits are reached
    # (until the 15-minute window or the UTC day is over), which in a job would hold the
    # worker until RQ's timeout. A 429 raises at once instead, and jobs retry later.
    client = Client(access_token=access_token, rate_limit_requests=False)
    # stravalib turns on its own token auto-refresh when STRAVA_CLIENT_ID and
    # STRAVA_CLIENT_SECRET are in the environment (as they are here), then warns on every
    # request that no refresh token was given. We refresh in authed_client instead, under a
    # row lock, and store the rotated refresh token, so turn its auto-refresh off.
    client.protocol.client_id = None
    client.protocol.client_secret = None
    # Count every response (status, endpoint, caller) and keep Strava's rate-limit headers,
    # for /metrics (app/services/strava_metrics.py).
    client.protocol.rsession.hooks["response"].append(record_response)
    return client


# Lets us change activities on Strava (renaming from the GUI). Not asked for by default:
# a user grants it when they first want to edit, by connecting again.
WRITE_SCOPE = "activity:write"


def authorization_url(state: str, write: bool = False) -> str:
    """Strava's consent page. `write` also asks for WRITE_SCOPE."""
    settings = get_settings()
    scopes: list[Any] = list(settings.strava_scopes)
    if write and WRITE_SCOPE not in scopes:
        scopes.append(WRITE_SCOPE)
    return new_client().authorization_url(
        client_id=settings.strava_client_id,
        redirect_uri=settings.strava_redirect_uri,
        scope=scopes,
        state=state,
    )


def can_write(account: StravaAccount) -> bool:
    """Whether the athlete granted WRITE_SCOPE when linking."""
    return WRITE_SCOPE in (account.scope or "").split(",")


@calls_strava_as("link")
def exchange_code(code: str) -> tuple[dict[str, Any], SummaryAthlete]:
    """Swap an OAuth code for tokens. Returns (token info, athlete)."""
    settings = get_settings()
    result = new_client().exchange_code_for_token(
        client_id=settings.strava_client_id,
        client_secret=settings.strava_client_secret.get_secret_value(),
        code=code,
        return_athlete=True,
    )
    if not isinstance(result, tuple):
        raise RuntimeError("Strava did not return the athlete")
    token, athlete = result
    if athlete is None:
        raise RuntimeError("Strava did not return the athlete")
    return dict(token), athlete


def apply_tokens(account: StravaAccount, token: dict[str, Any]) -> None:
    account.access_token_enc = encrypt(token["access_token"])
    account.refresh_token_enc = encrypt(token["refresh_token"])
    account.expires_at = datetime.fromtimestamp(int(token["expires_at"]), tz=UTC)


def _expiring(account: StravaAccount) -> bool:
    return account.expires_at - REFRESH_MARGIN <= datetime.now(UTC)


def authed_client(session: Session, account: StravaAccount) -> Client:
    """Return a client with a valid access token, refreshing and persisting it if needed.

    Strava invalidates the old refresh token when it issues a new one, so the refresh
    runs under a row lock and re-checks expiry: if another worker refreshed first, we
    use its token instead of spending the (now dead) refresh token we loaded earlier.
    """
    if _expiring(account):
        locked = session.exec(
            select(StravaAccount)
            .where(StravaAccount.id == account.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        if _expiring(locked):
            settings = get_settings()
            token = new_client().refresh_access_token(
                client_id=settings.strava_client_id,
                client_secret=settings.strava_client_secret.get_secret_value(),
                refresh_token=decrypt(locked.refresh_token_enc),
            )
            apply_tokens(locked, dict(token))
            session.add(locked)
            log.info("strava.token_refreshed", athlete_id=locked.athlete_id)
        session.commit()  # releases the row lock
        account = locked
    return new_client(decrypt(account.access_token_enc))


def grant_revoked(error: Exception) -> bool:
    """True if Strava says our tokens are no longer valid (athlete revoked access)."""
    if isinstance(error, exc.AccessUnauthorized):
        return True
    response = getattr(error, "response", None)
    return isinstance(error, exc.Fault) and getattr(response, "status_code", None) in (400, 401)


def _str(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "root", value))


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def activity_values(account: StravaAccount, a: SummaryActivity) -> dict[str, Any]:
    """Map a stravalib activity onto our columns. Units: metres, seconds, m/s."""
    return {
        "user_id": account.user_id,
        "athlete_id": account.athlete_id,
        "strava_id": a.id,
        "name": a.name,
        "sport_type": _str(a.sport_type) or _str(a.type),
        "start_date": a.start_date,
        "start_date_local": a.start_date_local,
        "timezone": _str(a.timezone),
        "distance_m": float(a.distance) if a.distance is not None else None,
        "moving_time_s": int(a.moving_time) if a.moving_time is not None else None,
        "elapsed_time_s": int(a.elapsed_time) if a.elapsed_time is not None else None,
        "total_elevation_gain_m": (
            float(a.total_elevation_gain) if a.total_elevation_gain is not None else None
        ),
        "average_speed_mps": float(a.average_speed) if a.average_speed is not None else None,
        "max_speed_mps": float(a.max_speed) if a.max_speed is not None else None,
        "average_heartrate": a.average_heartrate,
        "max_heartrate": a.max_heartrate,
        "elev_high_m": _float(a.elev_high),
        "elev_low_m": _float(a.elev_low),
        "start_lat": a.start_latlng.lat if a.start_latlng else None,
        "start_lng": a.start_latlng.lon if a.start_latlng else None,
        "end_lat": a.end_latlng.lat if a.end_latlng else None,
        "end_lng": a.end_latlng.lon if a.end_latlng else None,
        "achievement_count": a.achievement_count,
        "kudos_count": a.kudos_count,
        "workout_type": a.workout_type,
        "average_watts": a.average_watts,
        "kilojoules": a.kilojoules,
        "trainer": a.trainer,
        "commute": a.commute,
        "manual": a.manual,
        "private": a.private,
        "summary_polyline": a.map.summary_polyline if a.map else None,
        "gear_id": a.gear_id or None,
        "raw": a.model_dump(mode="json", exclude_none=True),
        # Only when the summary has it, so a sync never clears what full details stored.
        **({"device_name": a.device_name} if a.device_name else {}),
    }


# What the stored full details hold. Bump it whenever what's taken from full details changes
# (detail_values, or anything read from `raw` that only full details have): activities whose
# `details_version` is older then count as missing them, so backfills and the nightly trickle
# fetch them again. tests/test_details_version.py fails until a change to detail_values
# comes with a bump (or a deliberate update of the test).
DETAILS_VERSION = 1


def needs_details(row: StravaActivity) -> bool:
    """Whether an activity has no full details yet, or ones from an older DETAILS_VERSION.
    `needs_details_clause` is the same rule in SQL: change the two together."""
    return (row.details_version or 0) < DETAILS_VERSION


def needs_details_clause() -> Any:
    """`needs_details` as a SQL condition on strava_activities."""
    return func.coalesce(col(StravaActivity.details_version), 0) < DETAILS_VERSION


def detail_values(a: SummaryActivity) -> dict[str, Any]:
    """Columns only an activity's full details fill (`get_activity`, edits, webhook events).
    Left out for summaries, so a sync doesn't clear what full details stored. Full details
    set every one of them, None included: they're the latest word."""
    if not isinstance(a, DetailedActivity):
        return {}
    return {
        "device_name": a.device_name,
        "description": a.description,
        "calories_kcal": _float(a.calories),
        "average_temp_c": _float(a.average_temp),
        "perceived_exertion": _float(a.perceived_exertion),
        "details_fetched_at": datetime.now(UTC),
        "details_version": DETAILS_VERSION,
        "details_gone_at": None,
    }


def upsert_activity(
    session: Session, account: StravaAccount, activity: SummaryActivity
) -> uuid.UUID | None:
    """Insert or update by `strava_id`. Ownership follows the athlete's current link, so
    if the athlete was relinked to another user, existing rows move to that user.

    A summary (from a sync) is merged into the stored payload (`raw`), so what full details
    added (description, laps, splits, ...) stays; full details replace it.

    Either way it's marked seen now (`seen_at`), and no longer unlisted (`unlisted_at`, see
    `mark_unlisted`).

    Returns the row's id if it's new (inserted), or None if it was already here."""
    detailed = isinstance(activity, DetailedActivity)
    values = activity_values(account, activity) | detail_values(activity)
    values["seen_at"] = datetime.now(UTC)
    values["unlisted_at"] = None
    new_id = uuid.uuid4()
    stmt = insert(StravaActivity).values(id=new_id, **values)
    update_cols: dict[str, Any] = {k: stmt.excluded[k] for k in values if k != "strava_id"}
    if not detailed:
        update_cols["raw"] = col(StravaActivity.raw).op("||")(stmt.excluded.raw)
    update_cols["updated_at"] = func.now()
    upsert = stmt.on_conflict_do_update(index_elements=["strava_id"], set_=update_cols)
    # An update keeps the row's own id, so only an insert returns the one made here.
    row_id = session.exec(upsert.returning(col(StravaActivity.id))).scalar_one()
    if detailed:
        store_best_efforts(session, row_id, values["raw"], values.get("sport_type"))
    return new_id if row_id == new_id else None


def best_efforts_in(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """An activity's best efforts as `strava_best_efforts` rows (without `activity_id`), from
    its full details' payload (`raw["best_efforts"]`, as Strava sends them). An effort without
    a name (a string), or whose distance or time isn't a number from 0 to 2**31, is left out (never
    failing the store; a moving time or rank like that is left empty); times are truncated to
    whole seconds. The migration that made the table reads `raw` the
    same way."""

    def number(value: Any) -> float | None:
        """A number that fits the table's integer columns (0 up to 2**31), else None."""
        ok = isinstance(value, int | float) and not isinstance(value, bool)
        return float(value) if ok and 0 <= value < 2**31 else None

    rows = []
    for effort in raw.get("best_efforts") or []:
        if not isinstance(effort, dict):
            continue
        name = effort.get("name")
        distance, elapsed = number(effort.get("distance")), number(effort.get("elapsed_time"))
        if not isinstance(name, str) or not name or distance is None or elapsed is None:
            continue
        moving, rank = number(effort.get("moving_time")), number(effort.get("pr_rank"))
        rows.append(
            {
                "name": name[:50],
                "distance_m": distance,
                "elapsed_time_s": int(elapsed),
                "moving_time_s": None if moving is None else int(moving),
                "pr_rank": None if rank is None else int(rank),
            }
        )
    return rows


def store_best_efforts(
    session: Session, activity_id: uuid.UUID, raw: dict[str, Any], sport_type: str | None
) -> None:
    """Store the activity's best efforts from its full details (`raw`), replacing what was
    stored. Only runs have them: for any other sport they're removed (an edit that changed a
    run's sport, say). A run's answer without `best_efforts` at all (not even `[]`) keeps what's
    stored, in case an edit's answer from Strava leaves them out: a rename must never lose
    them."""
    is_run = sport_type in sport_types_for("Running")
    if is_run and "best_efforts" not in raw:
        return
    session.exec(delete(StravaBestEffort).where(col(StravaBestEffort.activity_id) == activity_id))
    rows = best_efforts_in(raw) if is_run else []
    if rows:
        session.exec(
            insert(StravaBestEffort).values(
                [{**r, "id": uuid.uuid4(), "activity_id": activity_id} for r in rows]
            )
        )


def get_account(session: Session, user_id: uuid.UUID) -> StravaAccount | None:
    return session.exec(select(StravaAccount).where(StravaAccount.user_id == user_id)).first()


def get_account_by_athlete(session: Session, athlete_id: int) -> StravaAccount | None:
    return session.exec(select(StravaAccount).where(StravaAccount.athlete_id == athlete_id)).first()


class UnlistedCheckIncompleteError(Exception):
    """check_unlisted couldn't ask Strava about some activities (they stay marked)."""


class LinkChangedError(Exception):
    """The account was unlinked or relinked to another athlete while a job was running."""


BATCH_SIZE = 100


@contextmanager
def still_linked(
    session: Session, account: StravaAccount, link: tuple[Any, Any]
) -> Iterator[StravaAccount]:
    """Lock the account row and check it still links the same user and athlete as when the
    job started; commit on exit. Raises LinkChangedError (writing nothing) if not.

    Lock order is always account row first, then activity and gear rows, matching the OAuth
    callback and unlink. So a relink either waits for this write and then cleans it up, or
    this sees the relink and writes nothing. Never call Strava while the lock is held: fetch
    first, then write in one short transaction.
    """
    row = session.exec(
        select(StravaAccount)
        .where(StravaAccount.id == account.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if row is None or (row.user_id, row.athlete_id) != link:
        session.rollback()
        raise LinkChangedError(str(account.id))
    yield row
    session.commit()


def write_if_still_linked(
    session: Session,
    account: StravaAccount,
    link: tuple[Any, Any],
    activities: list[SummaryActivity],
    completed_at: datetime | None = None,
    backfill_from: datetime | None = None,
) -> list[uuid.UUID]:
    """Write a batch of activities if the link is unchanged (see `still_linked`). Returns the
    ids of the new ones, once committed.

    For a full sync, `backfill_from` is when it (or the one it resumes) began: the batch's
    oldest start is saved as its place, in the same commit, so a sync stopped at any point
    resumes after the last batch stored. `completed_at` marks the sync finished: it becomes
    `last_synced_at`, and for a full sync the place is cleared (an incremental sync leaves an
    unfinished full sync's place for the next full sync)."""
    new: list[uuid.UUID] = []
    with still_linked(session, account, link) as row:
        for activity in activities:
            if (new_id := upsert_activity(session, row, activity)) is not None:
                new.append(new_id)
        if completed_at is not None:
            row.last_synced_at = completed_at
            if backfill_from is not None:  # a full sync finished: nothing left to resume
                row.backfill_before = row.backfill_started_at = None
        elif backfill_from is not None:
            starts = [a.start_date for a in activities if a.start_date is not None]
            if starts:
                oldest = min(starts)
                if row.backfill_before is None or oldest < row.backfill_before:
                    row.backfill_before = oldest
                row.backfill_started_at = row.backfill_started_at or backfill_from
        session.add(row)
    return new


def mark_unlisted(
    session: Session,
    account: StravaAccount,
    link: tuple[Any, Any],
    seen_before: datetime,
    started_after: datetime | None = None,
) -> int:
    """After a sync listed everything it covers (all of the athlete's activities, or for an
    incremental sync those that started after `started_after`), mark what it didn't list
    (`unlisted_at`, kept from the first time): deleted on Strava, perhaps, or made private
    there with no permission to see private ones. Only if STRAVA_FORGET_UNLISTED is on (see
    sync_activities). `check_unlisted` (a job of its own) then asks Strava about each, and
    deletes those it confirms are gone. Strava's API Policy asks for deletions within 48 hours;
    without the webhook, this and the nightly full sync (see jobs.maybe_start_nightly_syncs)
    are how they're noticed.

    Everything the sync listed was marked seen (`upsert_activity`) after `seen_before`, which
    is when the sync began (for a resumed full sync, when the first attempt began, so what the
    earlier attempts listed counts).

    Not being listed isn't proof: an incremental sync misses an activity whose start was moved
    on Strava to before its window, and any sync can skip one when an activity is deleted while
    it pages through (Strava's pages then shift by one). Hence asking, apart from the sync: a
    mark doesn't depend on any sync's window, and a sync never fails over it. Returns how many
    of the user's activities are marked now (new or not); raises LinkChangedError like the
    sync's writes."""
    unseen = [
        col(StravaActivity.user_id) == account.user_id,
        or_(col(StravaActivity.seen_at).is_(None), col(StravaActivity.seen_at) < seen_before),
        col(StravaActivity.unlisted_at).is_(None),
    ]
    if started_after is not None:
        unseen.append(col(StravaActivity.start_date) > started_after)
    with still_linked(session, account, link) as row:
        session.exec(update(StravaActivity).where(*unseen).values(unlisted_at=datetime.now(UTC)))
        return count_unlisted(session, row.user_id)


def count_unlisted(session: Session, user_id: uuid.UUID) -> int:
    return session.exec(
        select(func.count())
        .select_from(StravaActivity)
        .where(col(StravaActivity.user_id) == user_id, col(StravaActivity.unlisted_at).is_not(None))
    ).one()


# How many unlisted activities `check_unlisted` asks about before storing what it learned.
CHECK_BATCH = 20


@calls_strava_as("sync")
def check_unlisted(session: Session, user_id: uuid.UUID) -> dict[str, int]:
    """Ask Strava about each of the user's unlisted activities (`mark_unlisted`), oldest first,
    one request each: delete those it says are gone, and store the rest as Strava has them now
    (which clears the mark). What it learned is stored every CHECK_BATCH, so a job stopped
    midway (a timeout, a restart) loses little, and its retry carries on with what's still
    marked.

    A rate limit or a refused token stops it, raising after storing what it learned: the job's
    retry carries on. Any other error about one activity leaves it marked and moves on, so one
    Strava keeps failing on never stops the rest; once through, it raises
    UnlistedCheckIncompleteError, so the job's retry asks about those again. One Strava has
    but stravalib can't read is kept. Only what's still marked when it's deleted goes: a sync
    that listed it meanwhile cleared the mark.

    Does nothing (and asks nothing) unless STRAVA_FORGET_UNLISTED is on and the user is linked.
    Returns how many it deleted and kept (Strava has them); `left` (couldn't ask) is 0 unless
    it does nothing, since it raises instead."""
    result = {"removed": 0, "kept": 0, "left": 0}
    account = get_account(session, user_id)
    if account is None or not get_settings().strava_forget_unlisted:
        return result
    link = (account.user_id, account.athlete_id)
    client = authed_client(session, account)
    session.commit()  # hold nothing open across the Strava calls
    skipped: set[int] = set()
    while True:
        query = (
            select(StravaActivity.strava_id)
            .where(
                col(StravaActivity.user_id) == user_id,
                col(StravaActivity.unlisted_at).is_not(None),
            )
            .order_by(col(StravaActivity.start_date))
        )
        if skipped:
            query = query.where(col(StravaActivity.strava_id).not_in(skipped))
        batch = list(session.exec(query.limit(CHECK_BATCH)))
        session.commit()
        if not batch:
            break
        gone: list[int] = []
        still_there: list[DetailedActivity] = []
        readable_not: list[int] = []
        stop: Exception | None = None
        for strava_id in batch:
            try:
                still_there.append(client.get_activity(strava_id))
            except exc.ObjectNotFound:
                gone.append(strava_id)
            except ValidationError:
                # Strava has it (it answered with the activity), though stravalib can't read
                # it: kept as it was.
                log.warning("strava.unlisted_check_unreadable", strava_id=strava_id)
                readable_not.append(strava_id)
            except (requests.RequestException, exc.Fault, exc.RateLimitExceeded) as error:
                log.warning(
                    "strava.unlisted_check_failed", strava_id=strava_id, error=type(error).__name__
                )
                if _stop_fetching(error):
                    stop = error
                    break
                skipped.add(strava_id)  # stays marked, for the retry
        with still_linked(session, account, link) as row:
            for activity in still_there:  # Strava still has it: store it as it is now
                upsert_activity(session, row, activity)
            if readable_not:
                session.exec(
                    update(StravaActivity)
                    .where(
                        col(StravaActivity.user_id) == row.user_id,
                        col(StravaActivity.strava_id).in_(readable_not),
                    )
                    .values(unlisted_at=None, seen_at=datetime.now(UTC))
                )
            if gone:
                deleted = session.exec(
                    delete(StravaActivity).where(
                        col(StravaActivity.user_id) == row.user_id,
                        col(StravaActivity.strava_id).in_(gone),
                        col(StravaActivity.unlisted_at).is_not(None),
                    )
                ).rowcount
                result["removed"] += int(deleted or 0)
        result["kept"] += len(still_there) + len(readable_not)
        if stop is not None:
            log.info("strava.unlisted_checked", user_id=str(user_id), stopped=True, **result)
            stop.unlisted_removed = result["removed"]  # type: ignore[attr-defined]
            raise stop
    result["left"] = len(skipped)
    log.info("strava.unlisted_checked", user_id=str(user_id), **result)
    if skipped:
        # Fail (everything learned is stored) so the job's retry asks about these again soon,
        # rather than at the next sync: a passing error clears within the retries, and one that
        # lasts ends as a failed job (Admin > Jobs, TerminatorJobsFailing).
        left = UnlistedCheckIncompleteError(f"{len(skipped)} unlisted activities not checked")
        left.unlisted_removed = result["removed"]  # type: ignore[attr-defined]
        raise left
    return result


# --- Gear -----------------------------------------------------------------------------


def gear_values(account: StravaAccount, raw: dict[str, Any]) -> dict[str, Any]:
    """Columns from Strava's gear JSON as it came (stravalib's model drops fields it doesn't
    declare, such as `retired`, so `raw` is kept whole). Never our own fields (is_active,
    is_running, local_default): syncs don't change those."""
    g = DetailedGear.model_validate(raw)
    gear_id = str(g.id)
    return {
        "user_id": account.user_id,
        "athlete_id": account.athlete_id,
        "strava_id": gear_id,
        "kind": gear_kind(gear_id).value,
        "name": g.name,
        "brand_name": g.brand_name,
        "model_name": g.model_name,
        "description": g.description,
        "primary": g.primary,
        "retired": _retired(raw),
        "distance_m": float(g.distance) if g.distance is not None else None,
        # Postgres's clock, like the activities' updated_at it's compared with.
        "fetched_at": func.now(),
        "deleted_in_strava": False,
        "raw": raw,
    }


def _retired(raw: dict[str, Any]) -> bool | None:
    value = raw.get("retired")
    return value if isinstance(value, bool) else None


def fetch_gear_json(client: Client, gear_id: str) -> dict[str, Any]:
    """Strava's gear JSON, whole. The same request (and errors) as `client.get_gear`."""
    raw: dict[str, Any] = client.protocol.get("/gear/{id}", id=gear_id)
    DetailedGear.model_validate(raw)  # raises ValidationError, as get_gear would
    return raw


def upsert_gear(session: Session, account: StravaAccount, raw: dict[str, Any]) -> None:
    values = gear_values(account, raw)
    stmt = insert(StravaGear).values(id=uuid.uuid4(), **values)
    update_cols: dict[str, Any] = {k: stmt.excluded[k] for k in values if k != "strava_id"}
    update_cols["updated_at"] = func.now()
    session.exec(stmt.on_conflict_do_update(index_elements=["strava_id"], set_=update_cols))


def mark_gear_deleted(session: Session, account: StravaAccount, gear_id: str) -> None:
    """Record that Strava has no such gear, keeping any details fetched before. Its
    `fetched_at` moves on, so it isn't asked for again until one of its activities changes."""
    stmt = insert(StravaGear).values(
        id=uuid.uuid4(),
        user_id=account.user_id,
        athlete_id=account.athlete_id,
        strava_id=gear_id,
        kind=gear_kind(gear_id).value,
        fetched_at=func.now(),
        deleted_in_strava=True,
        raw={},
    )
    session.exec(
        stmt.on_conflict_do_update(
            index_elements=["strava_id"],
            set_={
                "user_id": stmt.excluded.user_id,
                "athlete_id": stmt.excluded.athlete_id,
                "fetched_at": stmt.excluded.fetched_at,
                "deleted_in_strava": True,
                "updated_at": func.now(),
            },
        )
    )


def gear_to_fetch(
    session: Session, user_id: uuid.UUID, only: Collection[str] | None = None
) -> set[str]:
    """Gear ids the user's activities use that need fetching from Strava: gear with no row
    yet, and gear an activity was written for after the gear was last fetched. `only`
    limits it to those ids.

    Every sync rewrites the activities it sees (bumping `updated_at`), so this is the gear of
    the activities synced since the gear's last fetch. Its Strava distance has changed. A
    fetch that failed leaves `fetched_at` behind, so later syncs keep retrying it. Gear Strava
    no longer has is recorded (`mark_gear_deleted`), so it isn't retried every sync.
    """
    gear_id = col(StravaActivity.gear_id)
    fetched_at = col(StravaGear.fetched_at)
    query = (
        select(gear_id)
        .outerjoin(StravaGear, col(StravaGear.strava_id) == gear_id)
        .where(col(StravaActivity.user_id) == user_id, gear_id.is_not(None))
    )
    if only is not None:
        query = query.where(gear_id.in_(only))
    rows = session.exec(
        query.group_by(gear_id, fetched_at).having(
            fetched_at.is_(None) | (fetched_at < func.max(StravaActivity.updated_at))
        )
    )
    return {g for g in rows if g}


def sync_gear(
    session: Session,
    client: Client,
    account: StravaAccount,
    link: tuple[Any, Any],
    gear_ids: Iterable[str],
) -> int:
    """Fetch these gear ids from Strava and store them. Returns how many were stored.

    Gear is extra detail, so a failure here never fails the activity sync. Gear Strava no
    longer has is recorded as deleted. Any other error is logged and the gear is left as it
    was, so `gear_to_fetch` returns it again on the next sync. On a rate limit or a rejected
    token the rest would fail too, so fetching stops there rather than spend more requests.
    """
    fetched: list[dict[str, Any]] = []
    deleted: list[str] = []
    for gear_id in sorted(gear_ids):
        try:
            fetched.append(fetch_gear_json(client, gear_id))
        except exc.ObjectNotFound:
            log.info("strava.gear_not_found", gear_id=gear_id)
            deleted.append(gear_id)
        except (requests.RequestException, exc.RateLimitExceeded, ValidationError) as error:
            log.warning("strava.gear_fetch_failed", gear_id=gear_id, error=type(error).__name__)
            if _stop_fetching(error):
                break
    if fetched or deleted:
        with still_linked(session, account, link) as row:
            for gear in fetched:
                upsert_gear(session, row, gear)
            for gear_id in deleted:
                mark_gear_deleted(session, row, gear_id)
    return len(fetched)


def athlete_gear(client: Client) -> list[dict[str, Any]] | None:
    """Every bike and pair of shoes on the athlete's profile, as summaries (id, name,
    primary, distance, and `retired` if Strava sends it), including gear no synced activity
    uses. None if the request failed (gear is extra detail: the sync goes on)."""
    try:
        raw: dict[str, Any] = client.protocol.get("/athlete")
    except (requests.RequestException, exc.RateLimitExceeded) as error:
        log.warning("strava.athlete_gear_failed", error=type(error).__name__)
        return None
    return [
        g
        for key in ("bikes", "shoes")
        for g in raw.get(key) or []
        if isinstance(g, dict) and isinstance(g.get("id"), str) and g["id"]
    ]


def apply_gear_summaries(
    session: Session, account: StravaAccount, link: tuple[Any, Any], summaries: list[dict[str, Any]]
) -> set[str]:
    """Update stored gear from the athlete profile's summaries (so a default changed on
    Strava, a rename or a retirement shows after the next sync), and return the ids not
    stored yet, to fetch in full."""
    by_id = {g["id"]: g for g in summaries}
    with still_linked(session, account, link) as row:
        stored = set(
            session.exec(
                select(StravaGear.strava_id).where(
                    StravaGear.user_id == row.user_id, col(StravaGear.strava_id).in_(by_id)
                )
            )
        )
        for gear_id in stored:
            g = by_id[gear_id]
            values: dict[str, Any] = {"primary": bool(g.get("primary")), "updated_at": func.now()}
            if isinstance(g.get("name"), str):
                values["name"] = g["name"]
            if isinstance(g.get("distance"), int | float):
                values["distance_m"] = float(g["distance"])
            if "retired" in g:
                values["retired"] = _retired(g)
            session.exec(
                update(StravaGear)
                .where(col(StravaGear.strava_id) == gear_id, col(StravaGear.user_id) == row.user_id)
                .values(**values)
            )
    return set(by_id) - stored


def _stop_fetching(error: Exception) -> bool:
    """True if more requests would fail the same way: rate limited, or our token rejected."""
    if isinstance(error, exc.RateLimitExceeded) or grant_revoked(error):
        return True
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None) == 429


# Told the ids of new activities (and their user) after each batch of them is committed:
# the place follow-up work for new activities starts from (see app/worker/followups.py).
OnNew = Callable[[uuid.UUID, list[uuid.UUID]], None]
# Told a user's gear ids that need fetching after a webhook event (a gear job each).
OnGear = Callable[[uuid.UUID, Collection[str]], object]


def is_full_sync(account: StravaAccount | None, full: bool) -> bool:
    """Whether a sync of this account is a full one: asked for, or none has completed yet."""
    return full or account is None or account.last_synced_at is None


@calls_strava_as("sync")
def sync_activities(
    session: Session, user_id: uuid.UUID, full: bool = False, on_new: OnNew | None = None
) -> dict[str, Any]:
    """Pull activities from Strava into Postgres. `on_new` hears about the new ones.

    Incremental syncs start from the last *completed* sync (minus an overlap). Until a
    sync has completed, every sync is a full one, so a backfill that failed partway is
    always finished by the next run instead of leaving a gap in older history.

    A full sync keeps its place (the oldest start stored, committed with each batch), so a
    full sync that was stopped (a deploy, a crash, a Strava outage) resumes there instead of
    paging through Strava from the newest activity again, if it began within RESUME_WITHIN.
    When it finishes, `last_synced_at` is when the *first* attempt began, so anything uploaded
    meanwhile is still within the next incremental sync's window.

    When it has listed everything it covers, and STRAVA_FORGET_UNLISTED is on, it marks what
    Strava didn't list (`mark_unlisted`): for a full sync, any activity; for an incremental one,
    those that started within its window. Its result's `unlisted` is how many of the user's
    activities are marked, for the job to queue a check (`check_unlisted`). It never deletes.

    If the account is relinked or unlinked mid-sync, the sync stops and writes nothing
    more, rather than writing the old link's data back.
    """
    account = get_account(session, user_id)
    if account is None:
        raise LookupError(f"user {user_id} has no linked Strava account")
    link = (account.user_id, account.athlete_id)

    started_at = datetime.now(UTC)
    after: datetime | None = None
    is_full = is_full_sync(account, full)
    if not is_full and account.last_synced_at is not None:
        after = account.last_synced_at - INCREMENTAL_OVERLAP
    # Resume an unfinished, recent full sync: Strava lists activities before a time newest
    # first. A second's overlap re-reads the activities at the boundary (upserts are idempotent).
    place, place_began = account.backfill_before, account.backfill_started_at
    resume = (
        is_full
        and place is not None
        and place_began is not None
        and started_at - place_began <= RESUME_WITHIN
    )
    before = place + timedelta(seconds=1) if resume and place is not None else None
    began = place_began if resume and place_began is not None else started_at
    backfill_from = began if is_full else None

    client = authed_client(session, account)
    if is_full and not resume and (place is not None or place_began is not None):
        # A stale place: start over, and forget it (a place only ever moves earlier, so the
        # new sync's batches couldn't replace it).
        account.backfill_before = account.backfill_started_at = None
        session.add(account)
    session.commit()  # hold no locks or snapshot while paging through Strava
    count = gear_count = new_count = unlisted = 0
    batch: list[SummaryActivity] = []

    def written(new: list[uuid.UUID]) -> None:
        nonlocal new_count
        new_count += len(new)
        if new and on_new is not None:
            on_new(user_id, new)

    try:
        for activity in client.get_activities(after=after, before=before):
            batch.append(activity)
            if len(batch) == BATCH_SIZE:
                written(
                    write_if_still_linked(
                        session, account, link, batch, backfill_from=backfill_from
                    )
                )
                count += len(batch)
                batch = []
        written(
            write_if_still_linked(
                session, account, link, batch, completed_at=began, backfill_from=backfill_from
            )
        )
        count += len(batch)
        # Everything it covers was listed: mark what wasn't, for check_unlisted to ask about.
        if get_settings().strava_forget_unlisted:
            unlisted = mark_unlisted(
                session, account, link, began if is_full else started_at, None if is_full else after
            )
        to_fetch = gear_to_fetch(session, user_id)
        session.commit()  # hold nothing open across the Strava calls
        # The profile lists gear no synced activity uses too (new shoes, old bikes).
        summaries = athlete_gear(client)
        if summaries is not None:
            to_fetch |= apply_gear_summaries(session, account, link, summaries)
        gear_count = sync_gear(session, client, account, link, to_fetch)
    except LinkChangedError:
        log.info("strava.sync_aborted_link_changed", user_id=str(user_id))
        return {
            "synced": count,
            "new": new_count,
            "aborted": "account was relinked or unlinked during sync",
        }
    log.info(
        "strava.sync_done",
        user_id=str(user_id),
        count=count,
        new=new_count,
        unlisted=unlisted,
        gear=gear_count,
        full=is_full,
        resumed_before=before.isoformat() if before else None,
    )
    return {
        "synced": count,
        "new": new_count,
        "unlisted": unlisted,
        "gear": gear_count,
        "full": is_full,
        "after": after.isoformat() if after else None,
        "resumed_before": before.isoformat() if before else None,
    }


def unlink_and_forget(session: Session, account: StravaAccount) -> None:
    """Delete the link and everything we hold from Strava for its user: their activities
    (with the weather and air quality looked up for them, which go with them), gear, and when
    notifications about them were last sent.
    Strava's API Policy requires it when a user revokes our access or asks for their data to
    be deleted. The account goes first: deleting it locks its row, so a sync writing a batch
    (`still_linked`) finishes before the data is deleted, or finds the link gone after."""
    user_id = account.user_id
    session.delete(account)
    session.flush()
    # Before their activities, as changing a workout does: it's locked below anyway.
    session.exec(locks.user_row(user_id))
    session.exec(delete(StravaActivity).where(col(StravaActivity.user_id) == user_id))
    session.exec(delete(StravaGear).where(col(StravaGear.user_id) == user_id))
    # When notifications about its activities were last sent: derived from them too.
    session.exec(
        update(User).where(col(User.id) == user_id).values(dict.fromkeys(NOTIFIED_AT_COLUMNS))
    )
    session.commit()


@calls_strava_as("unlink")
def revoke_and_unlink(session: Session, user_id: uuid.UUID) -> bool:
    """Revoke our access at Strava, then forget the tokens and everything synced from it
    (`unlink_and_forget`).

    Refreshes an expired access token first, since Strava rejects deauthorize with one.
    If Strava says the grant is already gone, unlinking still proceeds. Any other error
    propagates and the account is kept, so the user can retry rather than silently
    leaving the grant active with no way for us to revoke it.
    """
    account = get_account(session, user_id)
    if account is None:
        return False
    try:
        authed_client(session, account).deauthorize()
    except Exception as error:
        if not grant_revoked(error):
            raise
        log.info("strava.grant_already_revoked", athlete_id=account.athlete_id)
    unlink_and_forget(session, account)
    return True


# --- Webhook events -------------------------------------------------------------------
# Strava does not sign webhook events, so their content is only a hint. Every handler
# below re-checks with the Strava API, using the athlete's own token, before changing
# anything.


@calls_strava_as("event")
def sync_one_activity(
    session: Session,
    athlete_id: int,
    activity_id: int,
    on_new: OnNew | None = None,
    on_gear: OnGear | None = None,
) -> bool:
    """Store one activity from Strava (a webhook event). `on_new` hears about it if it's new;
    `on_gear` gets its gear if that needs fetching (a gear job does it, not this one)."""
    account = get_account_by_athlete(session, athlete_id)
    if account is None:
        return False
    link = (account.user_id, account.athlete_id)
    client = authed_client(session, account)
    try:
        activity = client.get_activity(activity_id)
    except exc.ObjectNotFound:
        # Deleted (or made private) since the event: nothing to store, and nothing a retry
        # would find. A delete event follows a deletion.
        session.commit()
        log.info("strava.webhook_activity_gone", activity_id=activity_id)
        return False
    session.commit()  # hold nothing open across the Strava call
    if activity.athlete is None or activity.athlete.id != athlete_id:
        log.warning("strava.webhook_owner_mismatch", activity_id=activity_id)
        return False
    try:
        new = write_if_still_linked(session, account, link, [activity])
        if new and on_new is not None:
            on_new(account.user_id, new)
        if activity.gear_id and on_gear is not None:  # only this activity's; syncs do the rest
            to_fetch = gear_to_fetch(session, account.user_id, only=[activity.gear_id])
            session.commit()
            if to_fetch:
                on_gear(account.user_id, to_fetch)
    except LinkChangedError:
        return False
    return True


@calls_strava_as("event")
def delete_activity(session: Session, athlete_id: int, activity_id: int) -> bool:
    """Delete our copy only if it belongs to this athlete and Strava no longer has it."""
    row = session.exec(
        select(StravaActivity).where(
            col(StravaActivity.strava_id) == activity_id,
            col(StravaActivity.athlete_id) == athlete_id,
        )
    ).first()
    account = get_account_by_athlete(session, athlete_id)
    if row is None or account is None:
        return False
    try:
        authed_client(session, account).get_activity(activity_id)
    except exc.ObjectNotFound:
        session.delete(row)
        session.commit()
        return True
    log.warning("strava.webhook_delete_not_confirmed", activity_id=activity_id)
    return False


@calls_strava_as("sync")
def forget_if_revoked(session: Session, user_id: uuid.UUID) -> bool:
    """After a sync failed with what looks like a revoked grant (`grant_revoked`), check with
    Strava, as for the webhook's deauthorization event, and if it's confirmed, unlink and delete
    what we hold from Strava (`unlink_if_revoked`). Without the webhook, this is how a revoke
    from Strava's side is noticed (the policy allows 30 days). Only if STRAVA_UNLINK_IF_REVOKED
    is on; otherwise it asks Strava nothing. Returns whether it unlinked."""
    if not get_settings().strava_unlink_if_revoked:
        return False
    account = get_account(session, user_id)
    if account is None:
        return False
    return unlink_if_revoked(session, account.athlete_id)


def note_event(session: Session, athlete_id: int) -> None:
    """Record that a webhook event for this athlete was handled (`last_event_at`): when the
    server last heard from Strava about them. Only that column, so it never races a sync."""
    session.exec(
        update(StravaAccount)
        .where(col(StravaAccount.athlete_id) == athlete_id)
        .values(last_event_at=server_time.now())
    )
    session.commit()


@calls_strava_as("event")
def unlink_if_revoked(session: Session, athlete_id: int) -> bool:
    """Unlink, deleting what we hold from Strava, only if Strava confirms the athlete really
    revoked our access."""
    account = get_account_by_athlete(session, athlete_id)
    if account is None:
        return False
    try:
        authed_client(session, account).get_athlete()
    except Exception as error:
        if not grant_revoked(error):
            raise
        unlink_and_forget(session, account)
        return True
    log.warning("strava.webhook_deauth_not_confirmed", athlete_id=athlete_id)
    return False


# --- Editing activities on Strava ---------------------------------------------------

NOTE_PREFIX = "Updated by terminator"
# Our note, at the end of a description, with whatever version wrote it.
_NOTE = re.compile(rf"\s*{re.escape(NOTE_PREFIX)} v\S+\s*$")


def with_note(description: str | None, version: str) -> str:
    """The description with our note at the end, replacing an earlier one, so renaming
    twice doesn't stack notes."""
    base = without_note(description)
    note = f"{NOTE_PREFIX} v{version}"
    return f"{base}\n\n{note}" if base else note


class EditError(Exception):
    """An edit on Strava didn't happen. `code` says why (the GUI's message code)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# How the API reports each EditError code.
EDIT_ERROR_STATUS = {
    "not_linked": (409, "No Strava account linked"),
    "edit_scope": (403, "Strava hasn't allowed edits: link again with the activity:write scope"),
    "edit_refused": (403, "Strava refused the change: link again with the activity:write scope"),
    "edit_not_found": (404, "Strava doesn't have that activity any more"),
    "edit_rate_limited": (429, "Strava's rate limit is used up; try again later"),
    "strava_revoked": (409, "Strava no longer allows access: link Strava again"),
    "edit_failed": (502, "Changing it on Strava failed; nothing changed"),
}


def rename_activity_now(
    user_id: uuid.UUID, strava_id: int, name: str, preset: bool = False
) -> None:
    """`rename_activity` with its own session, for routes (run it in a threadpool)."""
    with sync_session() as session:
        rename_activity(session, user_id, strava_id, name, preset)


@calls_strava_as("rename")
def rename_activity(
    session: Session, user_id: uuid.UUID, strava_id: int, name: str, preset: bool = False
) -> None:
    """Rename an activity on Strava, add our note to its description, then store what Strava
    returns, clearing any local-only name. `preset`: `name` is a name preset, so link the
    activity to it (otherwise any link is cleared). Nothing changes here if Strava refuses."""
    _write(
        session,
        user_id,
        strava_id,
        lambda current: {
            "name": name,
            "description": with_note(current.description, get_version()),
        },
        local={"local_name": None, "preset_name": name if preset else None},
    )


# The sport types Strava accepts (stravalib's list), for edits.
SPORT_TYPES: tuple[str, ...] = tuple(sorted(get_args(SportType.model_fields["root"].annotation)))
NO_GEAR = "none"  # what Strava takes as gear_id to remove an activity's gear


@dataclass(frozen=True)
class ActivityChanges:
    """Fields to change on Strava; None leaves one as it is. `gear_id` NO_GEAR removes it."""

    sport_type: str | None = None
    gear_id: str | None = None
    description: str | None = None  # without our note: it's added on the way out
    commute: bool | None = None
    trainer: bool | None = None


def edit_activity_now(user_id: uuid.UUID, strava_id: int, changes: ActivityChanges) -> set[str]:
    """`edit_activity` with its own session, for routes (run it in a threadpool)."""
    with sync_session() as session:
        return edit_activity(session, user_id, strava_id, changes)


@calls_strava_as("edit")
def edit_activity(
    session: Session, user_id: uuid.UUID, strava_id: int, changes: ActivityChanges
) -> set[str]:
    """Change an activity's sport type, gear, description or commute and trainer flags on
    Strava, then store what Strava returns. Like a rename it adds our note to the description.
    Only fields that differ from Strava's are sent. Nothing changes here if Strava refuses.
    Returns the gear whose Strava distance the edit changed (the activity's old and new gear,
    when it moved), for the caller to queue gear jobs for."""
    moved: set[str] = set()

    def fields(current: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if changes.sport_type is not None and changes.sport_type != _str(current.sport_type):
            out["sport_type"] = changes.sport_type
        if changes.gear_id is not None and changes.gear_id != (current.gear_id or NO_GEAR):
            out["gear_id"] = changes.gear_id
            moved.update(g for g in (current.gear_id, changes.gear_id) if g and g != NO_GEAR)
        for flag in ("commute", "trainer"):
            value = getattr(changes, flag)
            if value is not None and value != bool(getattr(current, flag)):
                out[flag] = value
        text = current.description if changes.description is None else changes.description
        out["description"] = with_note(text, get_version())
        return out

    _write(session, user_id, strava_id, fields)
    return moved


def _fetch_detail(session: Session, account: StravaAccount, strava_id: int) -> DetailedActivity:
    """One of this athlete's activities, in full, from Strava. Raises EditError for errors."""
    try:
        current = authed_client(session, account).get_activity(strava_id)
        session.commit()  # hold nothing open after the Strava call
    except exc.ObjectNotFound:
        raise EditError("edit_not_found") from None
    except exc.RateLimitExceeded:
        raise EditError("edit_rate_limited") from None
    except Exception as error:
        if getattr(getattr(error, "response", None), "status_code", None) == 429:
            raise EditError("edit_rate_limited") from None
        if grant_revoked(error):
            raise EditError("strava_revoked") from None
        log.warning("strava.activity_fetch_failed", strava_id=strava_id, exc_info=True)
        raise EditError("edit_failed") from None
    if current.athlete is None or current.athlete.id != account.athlete_id:
        raise EditError("edit_not_found")
    return current


@calls_strava_as("on_demand")
def fetch_description_now(user_id: uuid.UUID, strava_id: int) -> str | None:
    """An activity's description from Strava (the summaries syncs store have none), for the
    edit form. Raises EditError like an edit would. Run it in a threadpool."""
    with sync_session() as session:
        account = get_account(session, user_id)
        if account is None:
            raise EditError("not_linked")
        return _fetch_detail(session, account, strava_id).description


@calls_strava_as("on_demand")
def fetch_details_now(user_id: uuid.UUID, strava_id: int) -> None:
    """Fetch an activity's full details from Strava and store them, filling what summaries
    lack (calories, the description). Needs no write permission. Raises EditError (the
    `edit_*` codes) if Strava can't be asked. Run it in a threadpool."""
    with sync_session() as session:
        account = get_account(session, user_id)
        if account is None:
            raise EditError("not_linked")
        link = (account.user_id, account.athlete_id)
        detail = _fetch_detail(session, account, strava_id)
        try:
            write_if_still_linked(session, account, link, [detail])
        except LinkChangedError:
            raise EditError("not_linked") from None


class DetailsRateLimitedError(Exception):
    """Strava's rate limit is used up: a details job should try again later."""


class DetailsFailedError(Exception):
    """Strava couldn't be asked for an activity's details (down, or an unexpected error)."""


@calls_strava_as("details")
def fetch_details(session: Session, activity_id: uuid.UUID, *, only_missing: bool) -> str:
    """Fetch one stored activity's full details from Strava and store them, for a details
    job. With `only_missing`, an activity that has them already (from the current
    DETAILS_VERSION) is left alone (no Strava call). Returns what happened: "fetched",
    "had_details", "gone" (not stored, or Strava no longer has it), "inactive" (its owner was
    deactivated), "not_linked" (its athlete isn't linked any more) or "revoked" (Strava
    refuses our tokens: the athlete took back access; retrying wouldn't help). Raises
    DetailsRateLimitedError or DetailsFailedError when trying again later could work."""
    row = session.get(StravaActivity, activity_id)
    if row is None:
        return "gone"
    if only_missing and not needs_details(row):
        return "had_details"
    owner = session.get(User, row.user_id)
    if owner is None or not owner.is_active:
        return "inactive"  # deactivated: Strava's shared limits aren't spent on them
    account = get_account(session, row.user_id)
    if account is None or account.athlete_id != row.athlete_id:
        return "not_linked"
    link = (account.user_id, account.athlete_id)
    try:
        detail = _fetch_detail(session, account, row.strava_id)
    except EditError as error:
        if error.code == "edit_not_found":
            # Remembered, so backfills stop choosing it (and spending Strava calls on it).
            session.exec(
                update(StravaActivity)
                .where(col(StravaActivity.id) == activity_id)
                .values(details_gone_at=datetime.now(UTC))
            )
            session.commit()
            return "gone"
        if error.code == "strava_revoked":
            return "revoked"
        if error.code == "edit_rate_limited":
            raise DetailsRateLimitedError from None
        raise DetailsFailedError(error.code) from None
    try:
        write_if_still_linked(session, account, link, [detail])
    except LinkChangedError:
        return "not_linked"
    return "fetched"


@calls_strava_as("gear")
def fetch_one_gear(session: Session, user_id: uuid.UUID, gear_id: str) -> str:
    """Fetch one of the user's gear from Strava and store it, for a gear job (its distance
    changes whenever an activity is added to it or moved off it). Returns what happened:
    "fetched", "gone" (Strava has no such gear: recorded, as a sync does), "inactive" (the
    user was deactivated), "not_linked" or "revoked" (Strava refuses our tokens). Raises
    DetailsRateLimitedError when Strava's rate limit is used up (the job tries again later),
    and Strava's other errors as they are (retried too)."""
    owner = session.get(User, user_id)
    if owner is None or not owner.is_active:
        return "inactive"  # deactivated: Strava's shared limits aren't spent on them
    account = get_account(session, user_id)
    if account is None:
        return "not_linked"
    link = (account.user_id, account.athlete_id)
    raw: dict[str, Any] | None
    try:
        client = authed_client(session, account)
        session.commit()  # hold nothing open across the Strava call
        raw = fetch_gear_json(client, gear_id)
    except exc.ObjectNotFound:
        raw = None
    except Exception as error:
        if grant_revoked(error):
            return "revoked"
        if _stop_fetching(error):
            raise DetailsRateLimitedError from None
        raise
    try:
        with still_linked(session, account, link) as row:
            if raw is None:
                mark_gear_deleted(session, row, gear_id)
            else:
                upsert_gear(session, row, raw)
    except LinkChangedError:
        return "not_linked"
    return "gone" if raw is None else "fetched"


def missing_details_query(user_id: uuid.UUID | None) -> Any:
    """Stored activities without full details, or with ones from an older DETAILS_VERSION
    (`needs_details`), as (activity id, user id), for one user or everyone: only those of the
    athlete their owner has linked now, of active users, and not ones a details job found
    Strava doesn't have (`details_gone_at`)."""
    query = (
        select(StravaActivity.id, StravaActivity.user_id)
        .join(
            StravaAccount,
            (col(StravaAccount.user_id) == col(StravaActivity.user_id))
            & (col(StravaAccount.athlete_id) == col(StravaActivity.athlete_id)),
        )
        .join(User, col(User.id) == col(StravaActivity.user_id))
        .where(
            col(User.is_active),
            needs_details_clause(),
            col(StravaActivity.details_gone_at).is_(None),
        )
    )
    if user_id is not None:
        query = query.where(col(StravaActivity.user_id) == user_id)
    return query


def missing_details(
    session: Session,
    user_id: uuid.UUID | None,
    limit: int,
    offset: int = 0,
    *,
    in_turn: bool = False,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """missing_details_query, newest first: `limit` of them from `offset`. With `in_turn`,
    users take turns instead: every user's newest, then every user's second newest, and so on,
    so one user with thousands can't take them all. Reads our database only, never Strava."""
    newest_first = (col(StravaActivity.start_date).desc().nulls_last(), col(StravaActivity.id))
    if not in_turn:
        query = missing_details_query(user_id).order_by(*newest_first)
        return [(a, u) for a, u in session.exec(query.offset(offset).limit(limit))]
    turn = (
        func.row_number()
        .over(partition_by=col(StravaActivity.user_id), order_by=newest_first)
        .label("turn")
    )
    ranked = (
        missing_details_query(user_id)
        .add_columns(turn, col(StravaActivity.start_date).label("start_date"))
        .subquery()
    )
    query = (
        select(ranked.c.id, ranked.c.user_id)
        .order_by(ranked.c.turn, ranked.c.start_date.desc().nulls_last(), ranked.c.id)
        .offset(offset)
        .limit(limit)
    )
    return [(a, u) for a, u in session.exec(query)]


def without_note(description: str | None) -> str:
    """A description as the user wrote it: our note taken off the end."""
    return _NOTE.sub("", description or "").rstrip()


def _write(
    session: Session,
    user_id: uuid.UUID,
    strava_id: int,
    fields: Callable[[Any], dict[str, Any]],
    *,
    local: dict[str, Any] | None = None,
) -> None:
    """Fetch the activity from Strava, send `fields(current)` as an update, and store what
    Strava returns. Every edit goes through here: checks the write permission, that the
    activity is this athlete's, and maps Strava's errors to EditError."""
    account = get_account(session, user_id)
    if account is None:
        raise EditError("not_linked")
    if not can_write(account):
        raise EditError("edit_scope")
    link = (account.user_id, account.athlete_id)
    try:
        client = authed_client(session, account)
        # The summary we store has no description; fetch it so ours is added, not swapped in.
        current = client.get_activity(strava_id)
        session.commit()  # hold nothing open across Strava calls
        if current.athlete is None or current.athlete.id != account.athlete_id:
            raise EditError("edit_not_found")
        updated = client.update_activity(strava_id, **fields(current))
    except EditError:
        raise
    except exc.ObjectNotFound:
        raise EditError("edit_not_found") from None
    except exc.RateLimitExceeded:
        raise EditError("edit_rate_limited") from None
    except Exception as error:
        log.warning("strava.edit_failed", strava_id=strava_id, exc_info=True)
        raise EditError("edit_refused" if grant_revoked(error) else "edit_failed") from None
    log.info("strava.activity_edited", strava_id=strava_id, user_id=str(user_id))
    try:
        with still_linked(session, account, link) as row:
            upsert_activity(session, row, updated)
            if local:  # columns of ours that Strava doesn't have (activity_values never sets)
                session.exec(
                    update(StravaActivity)
                    .where(
                        col(StravaActivity.strava_id) == strava_id,
                        col(StravaActivity.user_id) == row.user_id,
                    )
                    .values(**local)
                )
    except LinkChangedError:
        pass  # changed on Strava; the account was relinked meanwhile, so keep nothing here
