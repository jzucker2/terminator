"""Strava integration built on stravalib.

stravalib is synchronous (requests), so everything here is sync. The API calls
these helpers through a threadpool; the RQ worker calls them directly.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, func, select
from stravalib import Client, exc
from stravalib.model import SummaryActivity, SummaryAthlete

from app.core.config import get_settings
from app.core.security import decrypt, encrypt
from app.models import StravaAccount, StravaActivity

log = structlog.get_logger(__name__)

# Refresh a little early so a token never expires mid-sync.
REFRESH_MARGIN = timedelta(minutes=5)
# Incremental syncs re-scan this far back from the last completed sync, to pick up
# edits and activities uploaded late (e.g. a watch synced days after the workout).
INCREMENTAL_OVERLAP = timedelta(days=7)


def new_client(access_token: str | None = None) -> Client:
    return Client(access_token=access_token)


def authorization_url(state: str) -> str:
    settings = get_settings()
    return new_client().authorization_url(
        client_id=settings.strava_client_id,
        redirect_uri=settings.strava_redirect_uri,
        scope=settings.strava_scopes,
        state=state,
    )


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
        "average_watts": a.average_watts,
        "kilojoules": a.kilojoules,
        "trainer": a.trainer,
        "commute": a.commute,
        "manual": a.manual,
        "private": a.private,
        "summary_polyline": a.map.summary_polyline if a.map else None,
        "raw": a.model_dump(mode="json", exclude_none=True),
    }


def upsert_activity(session: Session, account: StravaAccount, activity: SummaryActivity) -> None:
    """Insert or update by `strava_id`. Ownership follows the athlete's current link, so
    if the athlete was relinked to another user, existing rows move to that user."""
    values = activity_values(account, activity)
    stmt = insert(StravaActivity).values(id=uuid.uuid4(), **values)
    update_cols: dict[str, Any] = {k: stmt.excluded[k] for k in values if k != "strava_id"}
    update_cols["updated_at"] = func.now()
    session.exec(stmt.on_conflict_do_update(index_elements=["strava_id"], set_=update_cols))


def get_account(session: Session, user_id: uuid.UUID) -> StravaAccount | None:
    return session.exec(select(StravaAccount).where(StravaAccount.user_id == user_id)).first()


def get_account_by_athlete(session: Session, athlete_id: int) -> StravaAccount | None:
    return session.exec(select(StravaAccount).where(StravaAccount.athlete_id == athlete_id)).first()


class LinkChangedError(Exception):
    """The account was unlinked or relinked to another athlete while a job was running."""


BATCH_SIZE = 100


def write_if_still_linked(
    session: Session,
    account: StravaAccount,
    link: tuple[Any, Any],
    activities: list[SummaryActivity],
    completed_at: datetime | None = None,
) -> None:
    """Write a batch of activities, but only if the account still links the same user and
    athlete as when the job started. Sets `last_synced_at` if `completed_at` is given.

    Lock order is always account row first, then activity rows, matching the OAuth
    callback and unlink. So a relink either waits for this batch and then cleans it up,
    or this sees the relink and writes nothing. Strava is never called while the lock
    is held: activities are fetched first and written here in one short transaction.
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
    for activity in activities:
        upsert_activity(session, row, activity)
    if completed_at is not None:
        row.last_synced_at = completed_at
        session.add(row)
    session.commit()


def sync_activities(session: Session, user_id: uuid.UUID, full: bool = False) -> dict[str, Any]:
    """Pull activities from Strava into Postgres.

    Incremental syncs start from the last *completed* sync (minus an overlap). Until a
    sync has completed, every sync is a full one, so a backfill that failed partway is
    always finished by the next run instead of leaving a gap in older history.

    If the account is relinked or unlinked mid-sync, the sync stops and writes nothing
    more, rather than writing the old link's data back.
    """
    account = get_account(session, user_id)
    if account is None:
        raise LookupError(f"user {user_id} has no linked Strava account")
    link = (account.user_id, account.athlete_id)

    started_at = datetime.now(UTC)
    after: datetime | None = None
    if not full and account.last_synced_at is not None:
        after = account.last_synced_at - INCREMENTAL_OVERLAP

    client = authed_client(session, account)
    session.commit()  # hold no locks or snapshot while paging through Strava
    count = 0
    batch: list[SummaryActivity] = []
    try:
        for activity in client.get_activities(after=after):
            batch.append(activity)
            if len(batch) == BATCH_SIZE:
                write_if_still_linked(session, account, link, batch)
                count += len(batch)
                batch = []
        write_if_still_linked(session, account, link, batch, completed_at=started_at)
        count += len(batch)
    except LinkChangedError:
        log.info("strava.sync_aborted_link_changed", user_id=str(user_id))
        return {"synced": count, "aborted": "account was relinked or unlinked during sync"}
    log.info("strava.sync_done", user_id=str(user_id), count=count, full=after is None)
    return {"synced": count, "full": after is None, "after": after.isoformat() if after else None}


def revoke_and_unlink(session: Session, user_id: uuid.UUID) -> bool:
    """Revoke our access at Strava, then forget the tokens. Synced activities are kept.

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
    session.delete(account)
    session.commit()
    return True


# --- Webhook events -------------------------------------------------------------------
# Strava does not sign webhook events, so their content is only a hint. Every handler
# below re-checks with the Strava API, using the athlete's own token, before changing
# anything.


def sync_one_activity(session: Session, athlete_id: int, activity_id: int) -> bool:
    account = get_account_by_athlete(session, athlete_id)
    if account is None:
        return False
    link = (account.user_id, account.athlete_id)
    activity = authed_client(session, account).get_activity(activity_id)
    session.commit()  # hold nothing open across the Strava call
    if activity.athlete is None or activity.athlete.id != athlete_id:
        log.warning("strava.webhook_owner_mismatch", activity_id=activity_id)
        return False
    try:
        write_if_still_linked(session, account, link, [activity])
    except LinkChangedError:
        return False
    return True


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


def unlink_if_revoked(session: Session, athlete_id: int) -> bool:
    """Unlink only if Strava confirms the athlete really revoked our access."""
    account = get_account_by_athlete(session, athlete_id)
    if account is None:
        return False
    try:
        authed_client(session, account).get_athlete()
    except Exception as error:
        if not grant_revoked(error):
            raise
        session.delete(account)
        session.commit()
        return True
    log.warning("strava.webhook_deauth_not_confirmed", athlete_id=athlete_id)
    return False
