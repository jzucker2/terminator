"""What changed since a time (GET /changes), so the phone app pulls only that.

- Activities, measurements and daily totals: rows whose `updated_at` is after the cursor's time,
  less OVERLAP (a write's time is when its transaction began, so one committed a little after
  the last pull still turns up; the app stores by id, so seeing one twice is harmless), and what
  was deleted since, from `deletions` (written by triggers, kept KEEP).
- Gear and injuries: small lists, sent whole when they changed. The cursor holds a hash of each
  as it was, so there's nothing to record.
- `missing` on activities depends on the user's name presets and default gear, not only on the
  activity: the cursor holds a hash of those too, and if it differs, `refetch_activities`.

More than MAX_ITEMS of a kind, a cursor older than KEEP (its deletions may be cleared) or one
that isn't this server's: `reset`, and the app pulls everything the usual way.
"""

import base64
import binascii
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import structlog
from redis import Redis
from sqlalchemy import delete
from sqlmodel import Session, col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import counters
from app.models import (
    AppleHealthDaily,
    AppleHealthMeasurement,
    Injury,
    InjuryCheckIn,
    StravaActivity,
    User,
)
from app.models.changes import Changes, Deleted, Deletion
from app.models.strava import ActivityPublic
from app.services import activities, apple_health, gear, injuries, presets, push

log = structlog.get_logger(__name__)

OVERLAP = timedelta(minutes=10)
KEEP = timedelta(days=30)
# At most this many of a kind (changed, or deleted) in one answer; more is a `reset`.
MAX_ITEMS = 1000
CURSOR_VERSION = 1
# How often the worker clears old deletions (a Redis key, so once across workers).
PURGE_KEY = "terminator:deletions-purged"
PURGE_EVERY_S = 3600


@dataclass(frozen=True)
class Cursor:
    at: datetime  # the database's time when it was made
    basis: str  # what `missing` depends on
    gear: str
    injuries: str

    def encode(self) -> str:
        raw = json.dumps(
            {
                "v": CURSOR_VERSION,
                "t": self.at.isoformat(),
                "b": self.basis,
                "g": self.gear,
                "i": self.injuries,
            },
            separators=(",", ":"),
        )
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, text: str) -> "Cursor | None":
        """The cursor, or None if it isn't one of ours (then the app starts again)."""
        try:
            data = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
            if data["v"] != CURSOR_VERSION:
                return None
            at = datetime.fromisoformat(data["t"])
            if at.tzinfo is None:
                return None
            return cls(at, str(data["b"]), str(data["g"]), str(data["i"]))
        except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError):
            return None


def _hash(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


async def _basis(session: AsyncSession, user: User) -> str:
    """What every activity's `missing` depends on besides the activity: the user's presets and
    the ids of their default gear (`push.gaps`)."""
    defaults = sorted((await session.exec(push.default_gear(user.id))).all())
    return _hash({"presets": presets.presets(user), "default_gear": defaults})


async def _check_in_ids(session: AsyncSession, user: User) -> list[str]:
    """Every check-in of the user's, by id: in the injuries' hash, so adding or deleting any
    one (not only the latest, which the list shows) sends the list, and the app fetches the
    check-ins it needs again."""
    rows = await session.exec(
        select(InjuryCheckIn.id)
        .join(Injury, col(Injury.id) == col(InjuryCheckIn.injury_id))
        .where(col(Injury.user_id) == user.id)
        .order_by(col(InjuryCheckIn.id))
    )
    return [str(r) for r in rows]


async def changes(session: AsyncSession, user: User, since: str | None) -> Changes:
    now: datetime = (await session.exec(select(func.now()))).one()
    gear_list = await gear.list_gear(session, user.id)
    injury_list = await injuries.list_injuries(session, user.id)
    current = Cursor(
        at=now,
        basis=await _basis(session, user),
        gear=_hash([g.model_dump(mode="json") for g in gear_list]),
        injuries=_hash(
            {
                "list": [i.model_dump(mode="json") for i in injury_list],
                "check_ins": await _check_in_ids(session, user),
            }
        ),
    )
    cursor = current.encode()
    last = Cursor.decode(since) if since else None
    after = last.at - OVERLAP if last is not None else None
    if last is None or after is None or after < now - KEEP or last.at > now + OVERLAP:
        return Changes(cursor=cursor, reset=True)
    found = await _rows(session, user, after)
    if found is None:
        return Changes(cursor=cursor, reset=True)
    changed, measurements, days, deleted = found
    await activities.fill_missing(session, user, changed)
    return Changes(
        cursor=cursor,
        refetch_activities=current.basis != last.basis,
        activities=changed,
        measurements=measurements,
        days=days,
        gear=gear_list if current.gear != last.gear else None,
        injuries=injury_list if current.injuries != last.injuries else None,
        deleted=deleted,
    )


async def _rows(
    session: AsyncSession, user: User, after: datetime
) -> tuple[list[ActivityPublic], list[Any], list[Any], Deleted] | None:
    """What changed and was deleted after `after`, or None if it's more than MAX_ITEMS of a
    kind."""
    rows = list(
        await session.exec(
            select(StravaActivity)
            .where(col(StravaActivity.user_id) == user.id)
            .where(col(StravaActivity.updated_at) > after)
            .order_by(col(StravaActivity.start_date).desc().nulls_last(), col(StravaActivity.id))
            .limit(MAX_ITEMS + 1)
        )
    )
    measured = list(
        await session.exec(
            select(AppleHealthMeasurement)
            .where(col(AppleHealthMeasurement.user_id) == user.id)
            .where(col(AppleHealthMeasurement.updated_at) > after)
            .order_by(
                col(AppleHealthMeasurement.measured_at).desc(), col(AppleHealthMeasurement.id)
            )
            .limit(MAX_ITEMS + 1)
        )
    )
    day_list = list(
        await session.exec(
            select(col(AppleHealthDaily.day))
            .where(col(AppleHealthDaily.user_id) == user.id)
            .where(col(AppleHealthDaily.updated_at) > after)
            .distinct()
            .order_by(col(AppleHealthDaily.day).desc())
            .limit(MAX_ITEMS + 1)
        )
    )
    gone = list(
        await session.exec(
            select(Deletion.kind, Deletion.item)
            .where(col(Deletion.user_id) == user.id)
            .where(col(Deletion.deleted_at) > after)
            .order_by(col(Deletion.id))
            .limit(3 * MAX_ITEMS + 1)
        )
    )
    deleted = Deleted()
    for kind, item in gone:
        if kind == "activity":
            deleted.activities.append(uuid.UUID(item))
        elif kind == "measurement":
            deleted.measurements.append(uuid.UUID(item))
        elif kind == "day":
            deleted.days.append(date.fromisoformat(item))
    deleted.days = sorted(set(deleted.days), reverse=True)
    if len(gone) > 3 * MAX_ITEMS or any(
        len(found) > MAX_ITEMS
        for found in (
            rows,
            measured,
            day_list,
            deleted.activities,
            deleted.measurements,
            deleted.days,
        )
    ):
        return None
    return (
        [ActivityPublic.model_validate(r) for r in rows],
        [apple_health.public(m) for m in measured],
        await apple_health.days_of(session, user.id, day_list),
        deleted,
    )


def purge(session: Session, redis: Redis) -> int | None:
    """Clear deletions older than KEEP, at most once every PURGE_EVERY_S across workers (a
    Redis key, removed again if the delete fails, so the next maintenance run tries again).
    The number cleared (counted), or None if it wasn't time. From the worker's maintenance."""
    if not redis.set(PURGE_KEY, "1", nx=True, ex=PURGE_EVERY_S):
        return None
    try:
        cutoff = select(func.now() - KEEP).scalar_subquery()
        result = session.exec(delete(Deletion).where(col(Deletion.deleted_at) < cutoff))
        session.commit()
    except Exception:
        redis.delete(PURGE_KEY)
        raise
    cleared = int(result.rowcount or 0)
    if cleared:
        counters.add(redis, counters.DELETIONS_PURGED, cleared)
        log.info("changes.deletions_purged", cleared=cleared)
    return cleared


async def kept_count(session: AsyncSession) -> int:
    """Deletion records kept, for /metrics (30 days of deletions: an index-only count)."""
    return (await session.exec(select(func.count()).select_from(Deletion))).one()
