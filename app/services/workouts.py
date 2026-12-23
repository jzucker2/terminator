"""Workouts logged by hand: what was done, exercise by exercise (shared by the API and the GUI).

A workout has its own date, name and note, and entries in order: an exercise or a pose
(services/exercises.py) with its sets. It can be attached to one of the user's activities, which
has at most one; when the activity goes (deleted on Strava, or Strava unlinked) it stays, only
without it. So nothing of the activity's is copied into it but the day it's given.

An entry refers to its exercise by the public id, and shows its name as it is now; the name it
had when it was logged is kept beside it, for when one of the user's own is deleted.

Every change holds the user's row, so changes go one at a time: each is checked against, and
added to, what the last one stored.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import ColumnElement, literal
from sqlmodel import and_, case, col, delete, func, not_, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.models import StravaActivity, User
from app.models.base import utcnow
from app.models.exercise import ExerciseKind
from app.models.routine import RoutinePublic
from app.models.workout import (
    ENTRIES_MAX,
    Workout,
    WorkoutCreate,
    WorkoutEntry,
    WorkoutEntryIn,
    WorkoutEntryPublic,
    WorkoutList,
    WorkoutPublic,
    WorkoutSet,
    WorkoutUpdate,
)
from app.services import exercises, locks, names, paging, routines

MAX_PER_USER = 10_000


class WorkoutError(ValueError):
    """Something that can't be saved as given."""


@dataclass(frozen=True)
class WorkoutFilters:
    first: date | None = None  # done on or after
    last: date | None = None  # done on or before
    activity_id: uuid.UUID | None = None
    exercise_id: uuid.UUID | None = None  # with this exercise in it


# --- Reading ------------------------------------------------------------------------------


async def _public(
    session: AsyncSession, user_id: uuid.UUID, found: list[tuple[Workout, list[WorkoutEntry]]]
) -> list[WorkoutPublic]:
    used = {entry.exercise_id for _, entries in found for entry in entries}
    known = await exercises.by_ids(session, user_id, used)

    def public_entry(entry: WorkoutEntry) -> WorkoutEntryPublic:
        now = known.get(entry.exercise_id)
        return WorkoutEntryPublic(
            id=entry.id,
            exercise_id=entry.exercise_id,
            name=now.name if now else entry.exercise_name,
            kind=ExerciseKind(entry.exercise_kind),
            exercise_deleted=now is None,
            sets=[WorkoutSet.model_validate(s) for s in entry.sets],
            note=entry.note,
            attribution=now.attribution if now else None,
        )

    return [
        WorkoutPublic.model_validate(
            row.model_dump() | {"entries": [public_entry(e) for e in entries]}
        )
        for row, entries in found
    ]


async def _read(
    session: AsyncSession,
    where: list[ColumnElement[bool]],
    limit: int = 1,
    offset: int = 0,
    after: ColumnElement[bool] | None = None,
) -> tuple[int, int, list[tuple[Workout, list[WorkoutEntry]]]]:
    """How many match, how many come before the page, and the page, latest first, each with its
    entries: from `offset`, or the first `after` (a condition the list's end meets, from some
    row on); past the end, the last page. All from one statement, so a change made meanwhile
    can't leave a page that doesn't fit its count, or a workout without its entries."""
    latest_first = (col(Workout.done_on).desc(), col(Workout.created_at).desc(), col(Workout.id))
    matching = (
        select(
            col(Workout.id).label("id"),
            func.count().over().label("total"),
            func.row_number().over(order_by=latest_first).label("place"),
            (literal(offset) if after is None else func.count().filter(not_(after)).over()).label(
                "skipped"
            ),
        )
        .where(*where)
        .subquery()
    )
    total, skipped = matching.c.total, matching.c.skipped
    start = case((total > skipped, skipped), else_=(total - 1) // limit * limit)
    query = (
        select(Workout, WorkoutEntry, total, skipped)
        .join(matching, matching.c.id == col(Workout.id))
        .outerjoin(WorkoutEntry, col(WorkoutEntry.workout_id) == col(Workout.id))
        .where(matching.c.place > start, matching.c.place <= start + limit)
        .order_by(matching.c.place, col(WorkoutEntry.position))
        .execution_options(populate_existing=True)
    )
    count, before = 0, offset
    found: dict[uuid.UUID, tuple[Workout, list[WorkoutEntry]]] = {}
    for row, entry, count, before in await session.exec(query):  # noqa: B007
        entries = found.setdefault(row.id, (row, []))[1]
        if entry is not None:
            entries.append(entry)
    return count, before, list(found.values())


async def find(
    session: AsyncSession,
    user_id: uuid.UUID,
    filters: WorkoutFilters,
    limit: int,
    offset: int = 0,
    *,
    last_page: bool = False,
    cursor: str | None = None,
) -> WorkoutList:
    """The user's workouts, latest first: from `offset`, or right after `cursor` (a page's
    `next_cursor`; raises paging.CursorError for one it didn't give). `last_page`: past the end,
    give the last page (of `limit`) instead of nothing."""
    where = [col(Workout.user_id) == user_id]
    if filters.first is not None:
        where.append(col(Workout.done_on) >= filters.first)
    if filters.last is not None:
        where.append(col(Workout.done_on) <= filters.last)
    if filters.activity_id is not None:
        where.append(col(Workout.activity_id) == filters.activity_id)
    if filters.exercise_id is not None:
        where.append(
            col(Workout.id).in_(
                select(WorkoutEntry.workout_id).where(
                    col(WorkoutEntry.exercise_id) == filters.exercise_id
                )
            )
        )
    offset = min(offset, MAX_PER_USER)  # past anyone's end, and a number Postgres takes
    after = _after_cursor(cursor) if cursor is not None else None
    total, before, found = await _read(session, where, limit, offset, after)
    if before >= total and not last_page:
        found = []
    end = found[-1][0] if found and before + limit < total else None
    return WorkoutList(
        total=total,
        items=await _public(session, user_id, found),
        next_cursor=_cursor(end) if end else None,
    )


def _cursor(row: Workout) -> str:
    return paging.encode_key(
        "workouts", row.done_on.isoformat(), row.created_at.isoformat(), str(row.id)
    )


def _after_cursor(cursor: str) -> ColumnElement[bool]:
    """Those after a page's last in the list's order: day and time added, latest first, then
    id."""
    day, added, row_id = paging.decode_key("workouts", cursor, str, str, str)
    try:
        done_on, created_at = date.fromisoformat(day), datetime.fromisoformat(added)
    except ValueError:
        raise paging.CursorError("not a cursor") from None
    if created_at.tzinfo is None:
        raise paging.CursorError("not a cursor")
    last_id = paging.key_id(row_id)
    same_day = col(Workout.done_on) == done_on
    return or_(
        col(Workout.done_on) < done_on,
        and_(same_day, col(Workout.created_at) < created_at),
        and_(same_day, col(Workout.created_at) == created_at, col(Workout.id) > last_id),
    )


async def changed_since(
    session: AsyncSession,
    user_id: uuid.UUID,
    after: datetime,
    renamed: Collection[uuid.UUID],
    most: int,
) -> list[WorkoutPublic] | None:
    """Those that changed after a time, and those with any of these exercises (`renamed`, or
    deleted: a workout shows each one's name as it is now). None: more than `most`."""
    changed: ColumnElement[bool] = col(Workout.updated_at) > after
    if renamed:
        having = select(WorkoutEntry.workout_id).where(col(WorkoutEntry.exercise_id).in_(renamed))
        changed = changed | col(Workout.id).in_(having)
    total, _, found = await _read(session, [col(Workout.user_id) == user_id, changed], most)
    return await _public(session, user_id, found) if total <= most else None


async def _row(session: AsyncSession, user_id: uuid.UUID, workout_id: uuid.UUID) -> Workout | None:
    """As it is now, even if this session read it before (a change waits its turn)."""
    query = select(Workout).where(col(Workout.user_id) == user_id, col(Workout.id) == workout_id)
    return (await session.exec(query.execution_options(populate_existing=True))).first()


async def get(
    session: AsyncSession, user_id: uuid.UUID, workout_id: uuid.UUID
) -> WorkoutPublic | None:
    where = [col(Workout.user_id) == user_id, col(Workout.id) == workout_id]
    _, _, found = await _read(session, where)
    return (await _public(session, user_id, found))[0] if found else None


async def for_activity(
    session: AsyncSession, user_id: uuid.UUID, activity_id: uuid.UUID
) -> WorkoutPublic | None:
    found = await find(session, user_id, WorkoutFilters(activity_id=activity_id), 1)
    return found.items[0] if found.items else None


# --- Changing -----------------------------------------------------------------------------


async def _today(session: AsyncSession, user_id: uuid.UUID) -> date:
    user = await session.get(User, user_id)  # loaded already, as a rule: no query
    return server_time.today(user.time_zone if user is not None else None)


async def _check_day(session: AsyncSession, user_id: uuid.UUID, day: date) -> date:
    if day > await _today(session, user_id):
        raise WorkoutError("It can't be after today.")
    return day


async def activity_day(
    session: AsyncSession, user_id: uuid.UUID, activity: StravaActivity
) -> date | None:
    """The day it was, in the user's time zone."""
    if activity.start_date is None:
        return None
    user = await session.get(User, user_id)
    zone = server_time.zone(user.time_zone if user is not None else None)
    return activity.start_date.astimezone(zone).date()


async def _attach(
    session: AsyncSession, user_id: uuid.UUID, activity_id: uuid.UUID, workout: Workout | None
) -> StravaActivity:
    """The activity to attach (`workout`: the one it's for, if it's stored). Held until the
    transaction ends, so it can't be deleted before the workout that refers to it is stored;
    taken before the workout's row, as deleting an activity does. Raises WorkoutError."""
    query = (
        select(StravaActivity)
        .where(col(StravaActivity.user_id) == user_id, col(StravaActivity.id) == activity_id)
        .with_for_update(read=True, key_share=True)
    )
    activity = (await session.exec(query)).first()
    if activity is None:
        raise WorkoutError("That isn't one of your activities.")
    taken = (
        await session.exec(select(Workout.id).where(col(Workout.activity_id) == activity_id))
    ).first()
    if taken is not None and (workout is None or taken != workout.id):
        raise WorkoutError("That activity has a workout already: change that one.")
    return activity


async def _entries(
    session: AsyncSession,
    user_id: uuid.UUID,
    workout_id: uuid.UUID,
    given: list[WorkoutEntryIn],
    before: list[WorkoutEntry] | None = None,
    planned: RoutinePublic | None = None,
) -> list[WorkoutEntry]:
    """The rows for these entries. One whose exercise is deleted can stay if the workout had it
    (`before`), or if they're all a routine's (`planned`). Raises WorkoutError."""
    known = await exercises.by_ids(session, user_id, {entry.exercise_id for entry in given})
    rows = [
        WorkoutEntry(
            workout_id=workout_id,
            position=position,
            exercise_id=entry.exercise_id,
            exercise_name="",  # both below
            exercise_kind="",
            sets=[s.model_dump(exclude_none=True) for s in entry.sets],
            note=names.tidy_text(entry.note or ""),
        )
        for position, entry in enumerate(given)
    ]
    before = before or []
    was = exercises.same_entries(
        [(row.exercise_id, row.sets, row.note) for row in rows],
        [(old.exercise_id, old.sets, old.note) for old in before],
    )
    last = {old.exercise_id: old for old in before}
    for place, row in enumerate(rows):
        old = before[was[place]] if place in was else None
        if old:  # its name then, also if it's been renamed since
            row.exercise_name, row.exercise_kind = old.exercise_name, old.exercise_kind
        elif item := known.get(row.exercise_id):
            row.exercise_name, row.exercise_kind = item.name, item.kind.value
        elif old := last.get(row.exercise_id):  # one more of a deleted one
            row.exercise_name, row.exercise_kind = old.exercise_name, old.exercise_kind
        elif planned:  # the entries given are its own, in order
            plan = planned.entries[place]
            row.exercise_name, row.exercise_kind = plan.name, plan.kind.value
        else:
            raise WorkoutError(f"There's no exercise with the id {row.exercise_id}.")
    return rows


async def _entry_rows(session: AsyncSession, workout_id: uuid.UUID) -> list[WorkoutEntry]:
    query = (
        select(WorkoutEntry)
        .where(col(WorkoutEntry.workout_id) == workout_id)
        .order_by(col(WorkoutEntry.position))
        .execution_options(populate_existing=True)
    )
    return list(await session.exec(query))


async def _save(session: AsyncSession, user_id: uuid.UUID, row: Workout) -> WorkoutPublic:
    """Store it: what was stored, read before the commit lets the next change (or a delete)
    in."""
    row.updated_at = utcnow()  # also when only its entries changed
    session.add(row)
    await session.flush()
    # Its activity may have been deleted since it was read, which doesn't wait for the user's
    # row. From here it waits for this one.
    await session.refresh(row)
    saved = (await _public(session, user_id, [(row, await _entry_rows(session, row.id))]))[0]
    await session.commit()
    return saved


async def _by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str | None
) -> Workout | None:
    if client_id is None:
        return None
    query = select(Workout).where(Workout.user_id == user_id, Workout.client_id == client_id)
    return (await session.exec(query)).first()


async def create(
    session: AsyncSession, user_id: uuid.UUID, new: WorkoutCreate
) -> tuple[WorkoutPublic, bool]:
    """Log one: it, and whether it's new. With a `client_id` the user has stored already (a
    retry whose answer was lost), that one is returned as it is, whatever the rest of the
    request says, and nothing is stored. Raises WorkoutError."""
    await locks.hold_user(session, user_id)
    if found := await _by_client_id(session, user_id, new.client_id):
        entries = await _entry_rows(session, found.id)
        return (await _public(session, user_id, [(found, entries)]))[0], False
    count = select(func.count()).where(col(Workout.user_id) == user_id)
    if (await session.exec(count)).one() >= MAX_PER_USER:
        raise WorkoutError(f"You already have {MAX_PER_USER:,} workouts: delete an old one first.")
    day = new.done_on
    if new.activity_id is not None:
        activity = await _attach(session, user_id, new.activity_id, None)
        day = day or await activity_day(session, user_id, activity)
    routine, given = None, new.entries
    if new.routine_id is not None:
        routine = await routines.get(session, user_id, new.routine_id)
        if routine is None:
            raise WorkoutError("That isn't one of your routines.")
        given = [WorkoutEntryIn.model_validate(e.model_dump()) for e in routine.entries]
    row = Workout(
        user_id=user_id,
        activity_id=new.activity_id,
        done_on=await _check_day(session, user_id, day or await _today(session, user_id)),
        name=names.tidy(new.name or "") or (routine.name if routine else None),
        note=names.tidy_text(new.note or ""),
        client_id=new.client_id,
    )
    entries = await _entries(session, user_id, row.id, given, planned=routine)
    session.add(row)
    await session.flush()  # the workout before its entries: they refer to it
    session.add_all(entries)
    return await _save(session, user_id, row), True


async def update(
    session: AsyncSession, user_id: uuid.UUID, workout_id: uuid.UUID, changes: WorkoutUpdate
) -> WorkoutPublic | None:
    """Change the fields given; `entries` replaces them all. None: there's no such workout.
    Raises WorkoutError."""
    given = changes.model_fields_set
    await locks.hold_user(session, user_id)
    row = await _row(session, user_id, workout_id)
    if row is None:
        return None
    if changes.activity_id is not None and changes.activity_id != row.activity_id:
        await _attach(session, user_id, changes.activity_id, row)
    if changes.done_on is not None:
        await _check_day(session, user_id, changes.done_on)
    entries = None
    if changes.entries is not None:
        before = await _entry_rows(session, row.id)
        entries = await _entries(session, user_id, row.id, changes.entries, before)
    # Everything is checked: change it.
    if "name" in given:
        row.name = names.tidy(changes.name or "") or None
    if "note" in given:
        row.note = names.tidy_text(changes.note or "")
    if changes.done_on is not None:
        row.done_on = changes.done_on
    if "activity_id" in given:
        row.activity_id = changes.activity_id
    if entries is not None:
        await session.exec(delete(WorkoutEntry).where(col(WorkoutEntry.workout_id) == row.id))
        session.add_all(entries)
    return await _save(session, user_id, row)


async def remove(session: AsyncSession, user_id: uuid.UUID, workout_id: uuid.UUID) -> bool:
    """Delete it and its entries. False: there's no such workout."""
    await locks.hold_user(session, user_id)
    row = await _row(session, user_id, workout_id)
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    return True


# --- One entry at a time (the web app) ----------------------------------------------------


async def add_entry(
    session: AsyncSession,
    user_id: uuid.UUID,
    workout_id: uuid.UUID,
    new: WorkoutEntryIn,
    entry_id: uuid.UUID,
) -> bool:
    """Add an entry at the end, as `entry_id`: one the workout has already is a second click,
    and adds nothing. False: there's no such workout. Raises WorkoutError."""
    await locks.hold_user(session, user_id)
    row = await _row(session, user_id, workout_id)
    if row is None:
        return False
    before = await _entry_rows(session, row.id)
    if any(entry.id == entry_id for entry in before):
        return True
    if len(before) >= ENTRIES_MAX:
        raise WorkoutError(f"A workout can have at most {ENTRIES_MAX} exercises.")
    if await session.get(WorkoutEntry, entry_id) is not None:
        raise WorkoutError("That can't be added: go back and try again.")  # another workout's
    entry = (await _entries(session, user_id, row.id, [new]))[0]
    entry.id = entry_id
    entry.position = before[-1].position + 1 if before else 0
    session.add(entry)
    await _save(session, user_id, row)
    return True


async def change_entry(
    session: AsyncSession,
    user_id: uuid.UUID,
    workout_id: uuid.UUID,
    entry_id: uuid.UUID,
    *,
    sets: list[WorkoutSet] | None = None,
    note: str | None = None,
    up: bool = False,
    drop: bool = False,
) -> bool:
    """Give an entry these sets and this note, move it `up` one, or `drop` it. False: there's
    no such entry."""
    await locks.hold_user(session, user_id)
    row = await _row(session, user_id, workout_id)
    entries = await _entry_rows(session, row.id) if row is not None else []
    place = next((i for i, entry in enumerate(entries) if entry.id == entry_id), None)
    if row is None or place is None:
        return False
    entry = entries[place]
    if drop:
        await session.delete(entry)
    elif up:
        if place > 0:
            above = entries[place - 1]
            entry.position, above.position = above.position, entry.position
    else:
        entry.sets = [s.model_dump(exclude_none=True) for s in sets or []]
        entry.note = names.tidy_text(note or "")
    await _save(session, user_id, row)
    return True
