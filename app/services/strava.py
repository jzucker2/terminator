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
from stravalib import Client
from stravalib.model import SummaryActivity, SummaryAthlete

from app.core.config import get_settings
from app.core.security import decrypt, encrypt
from app.models import Activity, StravaAccount

log = structlog.get_logger(__name__)

# Refresh a little early so a token never expires mid-sync.
REFRESH_MARGIN = timedelta(minutes=5)
# Re-scan a small window on incremental syncs to pick up edits to recent activities.
INCREMENTAL_OVERLAP = timedelta(days=2)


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


def authed_client(session: Session, account: StravaAccount) -> Client:
    """Return a client with a valid access token, refreshing and persisting it if needed."""
    if account.expires_at - REFRESH_MARGIN <= datetime.now(UTC):
        settings = get_settings()
        token = new_client().refresh_access_token(
            client_id=settings.strava_client_id,
            client_secret=settings.strava_client_secret.get_secret_value(),
            refresh_token=decrypt(account.refresh_token_enc),
        )
        apply_tokens(account, dict(token))
        session.add(account)
        session.commit()
        log.info("strava.token_refreshed", athlete_id=account.athlete_id)
    return new_client(decrypt(account.access_token_enc))


def _str(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "root", value))


def activity_values(user_id: uuid.UUID, a: SummaryActivity) -> dict[str, Any]:
    """Map a stravalib activity onto our columns. Units: metres, seconds, m/s."""
    return {
        "user_id": user_id,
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


def upsert_activity(session: Session, user_id: uuid.UUID, activity: SummaryActivity) -> None:
    values = activity_values(user_id, activity)
    stmt = insert(Activity).values(id=uuid.uuid4(), **values)
    update_cols: dict[str, Any] = {
        k: stmt.excluded[k] for k in values if k not in ("strava_id", "user_id")
    }
    update_cols["updated_at"] = func.now()
    session.exec(stmt.on_conflict_do_update(index_elements=["strava_id"], set_=update_cols))


def get_account(session: Session, user_id: uuid.UUID) -> StravaAccount | None:
    return session.exec(select(StravaAccount).where(StravaAccount.user_id == user_id)).first()


def sync_activities(session: Session, user_id: uuid.UUID, full: bool = False) -> dict[str, Any]:
    """Pull activities from Strava into Postgres. Incremental unless `full`."""
    account = get_account(session, user_id)
    if account is None:
        raise LookupError(f"user {user_id} has no linked Strava account")

    after: datetime | None = None
    if not full:
        latest = session.exec(
            select(func.max(Activity.start_date)).where(Activity.user_id == user_id)
        ).one()
        if latest is not None:
            after = latest - INCREMENTAL_OVERLAP

    client = authed_client(session, account)
    count = 0
    for activity in client.get_activities(after=after):
        upsert_activity(session, user_id, activity)
        count += 1
        if count % 100 == 0:
            session.commit()

    account.last_synced_at = datetime.now(UTC)
    session.add(account)
    session.commit()
    log.info("strava.sync_done", user_id=str(user_id), count=count, full=full)
    return {"synced": count, "full": full, "after": after.isoformat() if after else None}


def sync_one_activity(session: Session, athlete_id: int, activity_id: int) -> bool:
    account = session.exec(
        select(StravaAccount).where(StravaAccount.athlete_id == athlete_id)
    ).first()
    if account is None:
        return False
    client = authed_client(session, account)
    upsert_activity(session, account.user_id, client.get_activity(activity_id))
    session.commit()
    return True


def delete_activity(session: Session, activity_id: int) -> None:
    row = session.exec(select(Activity).where(col(Activity.strava_id) == activity_id)).first()
    if row is not None:
        session.delete(row)
        session.commit()


def unlink_athlete(session: Session, athlete_id: int) -> None:
    account = session.exec(
        select(StravaAccount).where(StravaAccount.athlete_id == athlete_id)
    ).first()
    if account is not None:
        session.delete(account)
        session.commit()
