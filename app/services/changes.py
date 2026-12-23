"""What changed since a time (GET /changes), so the phone app pulls only that.

- Activities, measurements and daily totals: rows whose `updated_at` is after the cursor's time,
  less OVERLAP (a write's time is when its transaction began, so one committed a little after
  the last pull still turns up; the app stores by id, so seeing one twice is harmless), and what
  was deleted since, from `deletions` (written by triggers, kept KEEP).
- Check-ins: those added since (`created_at`: they're never edited), with what was deleted
  since, as for activities.
- Gear and injuries: small lists, sent whole when they changed. The cursor holds a hash of each
  as it was, so there's nothing to record. Adding or deleting any check-in still sends the
  injuries (for the app's 0.16.0, which fetches every injury's check-ins again then).
- Exercises: the user's own and their versions of the library's that changed, and what was
  deleted since. The library's comes back when their version of it goes, so that's sent as a
  change, not a deletion. The cursor holds the library's version: when a release changes it,
  `refetch_exercises`.
- Workouts: those that changed (a trigger counts losing their activity as a change), and, when
  the names of the user's exercises aren't as the cursor has them, those with one that changed
  or was deleted: their entries show it. More than MAX_WORKOUTS, or another library:
  `refetch_workouts`, not a `reset`, which would pull everything else too.
- Routines: a small list, sent whole as gear is, but the hash is of when each changed and what
  their exercises are called, so they're read only when they're sent.
- `missing` on activities depends on the user's name presets, default gear and post-run
  stretch settings, not only on the activity: the cursor holds a hash of those too, and if it
  differs, `refetch_activities`. A run's `stretch` also depends on the workouts after it: runs
  whose stretch window holds an activity that changed, was deleted or moved since (by its start,
  which deletions record) are sent again too (`_near_changed`).
- An activity's `conditions_summary` comes from its weather and air quality rows: an activity
  whose rows were stored or replaced since (their own `updated_at`) is sent again too. The
  activity's `updated_at` isn't touched, since syncs fetch gear used by activities written
  since the gear was (`strava.gear_to_fetch`).

All of an answer is read from one snapshot of the database, so its cursor says exactly what was
sent. What the app then pulls the usual way (after a `reset`, or `refetch_workouts`) it reads
later, so something may change and change back meanwhile, leaving the hashes as they were: the
cursor of a `reset` has none for the lists sent whole, so they come once more, and after either
one the names of exercises count as changed if any exercise has been touched at all (`_touched`).

What a cursor from an older server doesn't have counts as changed, so an update never makes
the app start again.

More than MAX_ITEMS of a kind, a cursor older than KEEP (its deletions may be cleared) or one
that isn't this server's: `reset`, and the app pulls everything the usual way.
"""

import base64
import binascii
import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

import structlog
from redis import Redis
from sqlalchemy import ColumnElement, delete, or_
from sqlalchemy.orm import aliased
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
from app.models.injury import CheckInChange
from app.models.strava import ActivityPublic
from app.services import (
    activities,
    apple_health,
    conditions,
    exercise_library,
    exercises,
    gear,
    injuries,
    locks,
    presets,
    push,
    routines,
    workouts,
)

log = structlog.get_logger(__name__)

OVERLAP = timedelta(minutes=10)
KEEP = timedelta(days=30)
# At most this many of a kind (changed, or deleted) in one answer; more is a `reset`.
MAX_ITEMS = 1000
# Workouts are large (each has all its sets): at most a page of GET /workouts in one answer.
MAX_WORKOUTS = 100
CURSOR_VERSION = 1
# Starts a cursor's `names` when the app pulls workouts itself: `_touched`, not their names.
TOUCHED = "?"
# How often the worker clears old deletions (a Redis key, so once across workers).
PURGE_KEY = "terminator:deletions-purged"
PURGE_EVERY_S = 3600
# The kinds of deletion records sent in `deleted` (`moved` isn't a deletion).
DELETED_KINDS = ("activity", "measurement", "day", "check_in", "exercise", "workout")


@dataclass(frozen=True)
class Cursor:
    at: datetime  # the database's time when it was made
    basis: str  # what `missing` depends on
    gear: str
    injuries: str
    # Since 0.96.0: "" in a cursor from before.
    library: str = ""
    names: str = ""  # of the user's exercises, or TOUCHED and `_touched`
    routines: str = ""

    def encode(self) -> str:
        raw = json.dumps(
            {
                "v": CURSOR_VERSION,
                "t": self.at.isoformat(),
                "b": self.basis,
                "g": self.gear,
                "i": self.injuries,
                "l": self.library,
                "n": self.names,
                "r": self.routines,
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
            later = (str(data.get(key, "")) for key in ("l", "n", "r"))
            return cls(at, str(data["b"]), str(data["g"]), str(data["i"]), *later)
        except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError):
            return None


def _hash(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


async def _basis(session: AsyncSession, user: User) -> str:
    """What every activity's `missing` depends on besides the activity: the user's presets, the
    ids of their default gear and the post-run stretch window, or None with it off
    (`push.gaps`)."""
    defaults = sorted((await session.exec(push.default_gear(user.id))).all())
    return _hash(
        {
            "presets": presets.presets(user),
            "default_gear": defaults,
            "stretch": push.stretch_window(user),
        }
    )


def _near_changed(user: User, after: datetime) -> ColumnElement[bool] | None:
    """Runs (StravaActivity rows) whose post-run stretch may have changed since `after`: an
    activity of the user's that changed since, or one deleted or moved since (by the start it
    had: `deletions` kinds `activity` and `moved`), starts after the run began and within its
    stretch window (as `push.stretched` looks). Any activity, not only stretches:
    a workout renamed away from "stretch" no longer shows its old name. None with the stretch
    off (no run misses one)."""
    window_h = push.stretch_window(user)
    if window_h is None:
        return None
    start = col(StravaActivity.start_date)
    deadline = push.stretch_deadline_sql(window_h)
    other = aliased(StravaActivity, name="nearby")
    changed = (
        select(other.id)
        .where(
            col(other.user_id) == user.id,
            col(other.id) != col(StravaActivity.id),
            col(other.updated_at) > after,
            col(other.start_date) > start,
            col(other.start_date) <= deadline,
        )
        .exists()
    )
    deleted = (
        select(Deletion.id)
        .where(
            col(Deletion.user_id) == user.id,
            col(Deletion.kind).in_(("activity", "moved")),
            col(Deletion.deleted_at) > after,
            col(Deletion.at) > start,
            col(Deletion.at) <= deadline,
        )
        .exists()
    )
    return col(StravaActivity.sport_type).in_(push.RUN_SPORTS) & (changed | deleted)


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


async def _touched(session: AsyncSession, user: User) -> str:
    """Another once any of the user's exercises is added, changed or deleted, whatever it is
    now: unlike a hash of their names, it never goes back to what it was."""
    query = select(func.max(Deletion.id)).where(
        col(Deletion.user_id) == user.id, col(Deletion.kind) == "exercise"
    )
    last_deleted = (await session.exec(query)).one()
    return TOUCHED + _hash([await exercises.stamps(session, user.id), last_deleted])


async def _snapshot(session: AsyncSession, user: User) -> None:
    """From here to the end of the transaction, everything is read as it is now, the user
    too."""
    await session.commit()  # the login's; an isolation level is set before the first query
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    query = select(User).where(col(User.id) == user.id)
    if (await session.exec(query.execution_options(populate_existing=True))).first() is None:
        raise locks.AccountGoneError


async def changes(session: AsyncSession, user: User, since: str | None) -> Changes:
    await _snapshot(session, user)
    now: datetime = (await session.exec(select(func.now()))).one()
    gear_list = await gear.list_gear(session, user.id)
    injury_list = await injuries.list_injuries(session, user.id)
    library = exercise_library.version()
    names = _hash(await exercises.own_names(session, user.id))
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
        library=library,
        names=names,
        routines=_hash(
            [library, names, routines.version(), await routines.stamps(session, user.id)]
        ),
    )
    cursor = current.encode()
    touched = await _touched(session, user)
    # For when the app goes on to pull everything, or workouts, itself.
    pulling = replace(current, gear="", injuries="", names=touched, routines="").encode()
    last = Cursor.decode(since) if since else None
    after = last.at - OVERLAP if last is not None else None
    if last is None or after is None or after < now - KEEP or last.at > now + OVERLAP:
        return Changes(cursor=pulling, reset=True)
    found = await _rows(session, user, after)
    if found is None:
        return Changes(cursor=pulling, reset=True)
    changed, measurements, days, check_ins, deleted = found
    await activities.fill_missing(session, user, changed)
    moved = {*await exercises.changed_since(session, user.id, after), *deleted.exercises}
    items = await exercises.by_ids(session, user.id, moved)
    deleted.exercises = [key for key in deleted.exercises if key not in items]
    logged = None
    if current.library == last.library:
        names_now = touched if last.names.startswith(TOUCHED) else current.names
        renamed = moved if names_now != last.names else set()
        logged = await workouts.changed_since(session, user.id, after, renamed, MAX_WORKOUTS)
    if logged is None:
        cursor = replace(current, names=touched).encode()
    return Changes(
        cursor=cursor,
        refetch_activities=current.basis != last.basis,
        activities=changed,
        measurements=measurements,
        days=days,
        gear=gear_list if current.gear != last.gear else None,
        injuries=injury_list if current.injuries != last.injuries else None,
        check_ins=check_ins,
        exercises=sorted(items.values(), key=lambda item: (item.name.lower(), item.id)),
        refetch_exercises=current.library != last.library,
        workouts=logged or [],
        refetch_workouts=logged is None,
        routines=(
            await routines.find(session, user.id) if current.routines != last.routines else None
        ),
        deleted=deleted,
    )


async def _rows(
    session: AsyncSession, user: User, after: datetime
) -> tuple[list[ActivityPublic], list[Any], list[Any], list[CheckInChange], Deleted] | None:
    """What changed and was deleted after `after`, or None if it's more than MAX_ITEMS of a
    kind."""
    touched: ColumnElement[bool] = or_(
        col(StravaActivity.updated_at) > after,
        # Its weather or air quality arrived (or was replaced) since: its summary changed.
        col(StravaActivity.id).in_(conditions.changed_since(after)),
    )
    if (near := _near_changed(user, after)) is not None:
        touched = or_(touched, near)
    rows = list(
        await session.exec(
            select(StravaActivity)
            .where(col(StravaActivity.user_id) == user.id)
            .where(touched)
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
    checked = list(
        await session.exec(
            select(InjuryCheckIn)
            .join(Injury, col(Injury.id) == col(InjuryCheckIn.injury_id))
            .where(col(Injury.user_id) == user.id)
            .where(col(InjuryCheckIn.created_at) > after)
            .order_by(col(InjuryCheckIn.checked_on).desc(), col(InjuryCheckIn.created_at).desc())
            .limit(MAX_ITEMS + 1)
        )
    )
    gone = list(
        await session.exec(
            select(Deletion.kind, Deletion.item)
            .where(col(Deletion.user_id) == user.id)
            .where(col(Deletion.kind).in_(DELETED_KINDS))
            .where(col(Deletion.deleted_at) > after)
            .order_by(col(Deletion.id))
            .limit(len(DELETED_KINDS) * MAX_ITEMS + 1)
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
        elif kind == "check_in":
            deleted.check_ins.append(uuid.UUID(item))
        elif kind == "exercise":
            deleted.exercises.append(uuid.UUID(item))
        elif kind == "workout":
            deleted.workouts.append(uuid.UUID(item))
    deleted.days = sorted(set(deleted.days), reverse=True)
    deleted.exercises = list(dict.fromkeys(deleted.exercises))  # one changed and undone twice
    if len(gone) > len(DELETED_KINDS) * MAX_ITEMS or any(
        len(found) > MAX_ITEMS
        for found in (
            rows,
            measured,
            day_list,
            checked,
            deleted.activities,
            deleted.measurements,
            deleted.days,
            deleted.check_ins,
            deleted.exercises,
            deleted.workouts,
        )
    ):
        return None
    return (
        [ActivityPublic.model_validate(r) for r in rows],
        [apple_health.public(m) for m in measured],
        await apple_health.days_of(session, user.id, day_list),
        [CheckInChange.model_validate(c) for c in checked],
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
