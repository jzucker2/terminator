"""Routines: exercises and poses in order with the sets to aim for, to log a workout from (shared
by the API and the GUI). `workouts.create` does the logging; what's logged is a copy, so
changing or deleting a routine never changes a workout.

The built-in ones (app/data/routines.json, ours) are read once per process, never stored and
never changed: a user makes their own copy. Users' own are a row each, with their entries in
it, since those are only ever read whole. An entry refers to its exercise as a workout's does.

Every change holds the user's row, so changes go one at a time.
"""

import hashlib
import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.base import utcnow
from app.models.exercise import ExerciseKind
from app.models.routine import (
    ENTRIES_MAX,
    SETS_MAX,
    Routine,
    RoutineCreate,
    RoutineEntryIn,
    RoutinePublic,
    RoutineSource,
    RoutineUpdate,
)
from app.models.workout import Workout, WorkoutEntry, WorkoutEntryPublic, WorkoutSet
from app.services import exercises, locks, names
from app.services.exercise_library import item_id

MAX_PER_USER = 100
DATA = Path(__file__).resolve().parents[1] / "data" / "routines.json"
# Never change it, or a built-in routine's slug: their ids are made from them.
NAMESPACE = uuid.UUID("0f4cf3a6-6c1c-4c55-8f0e-0a4b8f3f2d61")


class RoutineError(ValueError):
    """Something that can't be saved as given."""


BUILT_IN = "That one is built in: make your own copy to change it."
NO_NAME = "Give it a name."


@lru_cache(maxsize=1)
def library() -> dict[uuid.UUID, dict[str, Any]]:
    """The built-in routines, by id, with their entries as a row stores them (but no names)."""
    found = {}
    for given in json.loads(DATA.read_text(encoding="utf-8")):
        key = uuid.uuid5(NAMESPACE, given["slug"])
        entries = [
            {
                "id": str(uuid.uuid5(key, str(place))),
                "exercise_id": str(item_id(ExerciseKind(entry["kind"]), entry["exercise"])),
                "name": entry["exercise"],
                "kind": entry["kind"],
                "sets": entry["sets"],
                "note": entry.get("note"),
            }
            for place, entry in enumerate(given["entries"])
        ]
        found[key] = {"id": key, "name": given["name"], "note": given["note"], "entries": entries}
    return found


@lru_cache(maxsize=1)
def version() -> str:
    """A hash of the built-in ones: another once a release changes any."""
    return hashlib.sha256(DATA.read_bytes()).hexdigest()[:16]


# --- Reading ------------------------------------------------------------------------------


async def _public(
    session: AsyncSession, user_id: uuid.UUID, found: Sequence[Routine | dict[str, Any]]
) -> list[RoutinePublic]:
    """These routines (rows, or the library's), their exercises named as they are now."""
    rows: list[dict[str, Any]] = [
        row.model_dump() | {"source": RoutineSource.own}
        if isinstance(row, Routine)
        else row | {"source": RoutineSource.library}
        for row in found
    ]
    used = {uuid.UUID(entry["exercise_id"]) for row in rows for entry in row["entries"]}
    known = await exercises.by_ids(session, user_id, used)

    def public_entry(entry: dict[str, Any]) -> WorkoutEntryPublic:
        now = known.get(uuid.UUID(entry["exercise_id"]))
        return WorkoutEntryPublic.model_validate(
            entry
            | {
                "name": now.name if now else entry["name"],
                "exercise_deleted": now is None,
                "attribution": now.attribution if now else None,
            }
        )

    return [
        RoutinePublic.model_validate(row | {"entries": [public_entry(e) for e in row["entries"]]})
        for row in rows
    ]


async def find(
    session: AsyncSession, user_id: uuid.UUID, source: RoutineSource | None = None
) -> list[RoutinePublic]:
    """The user's own by name, then the built-in ones; or only one of the two."""
    found: list[Routine | dict[str, Any]] = []
    if source is not RoutineSource.library:
        query = (
            select(Routine)
            .where(col(Routine.user_id) == user_id)
            .order_by(func.lower(col(Routine.name)), col(Routine.name), col(Routine.id))
            .execution_options(populate_existing=True)
        )
        found += (await session.exec(query)).all()
    if source is not RoutineSource.own:
        found += library().values()
    return await _public(session, user_id, found)


async def stamps(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[uuid.UUID, datetime]]:
    """The user's own, each with when it last changed: whether any did, without reading them."""
    query = select(Routine.id, Routine.updated_at).where(col(Routine.user_id) == user_id)
    return list(await session.exec(query.order_by(col(Routine.id))))


async def choices(
    session: AsyncSession, user_id: uuid.UUID
) -> dict[RoutineSource, list[tuple[uuid.UUID, str]]]:
    """Their ids and names, to pick one from."""
    query = (
        select(Routine.id, Routine.name)
        .where(col(Routine.user_id) == user_id)
        .order_by(func.lower(col(Routine.name)), col(Routine.name), col(Routine.id))
    )
    return {
        RoutineSource.own: list(await session.exec(query)),
        RoutineSource.library: [(key, row["name"]) for key, row in library().items()],
    }


async def _row(session: AsyncSession, user_id: uuid.UUID, routine_id: uuid.UUID) -> Routine | None:
    """One of the user's own as it is now, even if this session read it before."""
    query = select(Routine).where(col(Routine.user_id) == user_id, col(Routine.id) == routine_id)
    return (await session.exec(query.execution_options(populate_existing=True))).first()


async def get(
    session: AsyncSession, user_id: uuid.UUID, routine_id: uuid.UUID
) -> RoutinePublic | None:
    found = library().get(routine_id) or await _row(session, user_id, routine_id)
    return (await _public(session, user_id, [found]))[0] if found else None


# --- Changing -----------------------------------------------------------------------------


async def _entries(
    session: AsyncSession,
    user_id: uuid.UUID,
    given: Sequence[tuple[uuid.UUID, RoutineEntryIn]],
    before: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """These entries, each with its id, as a row stores them. One whose exercise is deleted can
    stay if the routine had it (`before`). Raises RoutineError."""
    known = await exercises.by_ids(session, user_id, {entry.exercise_id for _, entry in given})
    stored: list[dict[str, Any]] = [
        {
            "id": str(entry_id),
            "exercise_id": str(entry.exercise_id),
            "sets": [s.model_dump(exclude_none=True) for s in entry.sets],
            "note": names.tidy_text(entry.note or ""),
        }
        for entry_id, entry in given
    ]

    def plain(entries: list[dict[str, Any]]) -> list[exercises.Entry]:
        return [(uuid.UUID(e["exercise_id"]), e["sets"], e["note"]) for e in entries]

    was = exercises.same_entries(plain(stored), plain(before))
    last = {entry["exercise_id"]: entry for entry in before}
    for place, entry in enumerate(stored):
        exercise = entry["exercise_id"]
        if item := known.get(uuid.UUID(exercise)):
            entry |= {"name": item.name, "kind": item.kind.value}
        elif old := before[was[place]] if place in was else last.get(exercise):
            entry |= {"name": old["name"], "kind": old["kind"]}
        else:
            raise RoutineError(f"There's no exercise with the id {exercise}.")
    return stored


async def _from_workout(
    session: AsyncSession, user_id: uuid.UUID, workout_id: uuid.UUID
) -> tuple[list[RoutineEntryIn], list[dict[str, Any]]]:
    """A workout's entries as a routine's, and as `_entries` takes what was there before (for
    exercises deleted since). Raises RoutineError."""
    query = (
        select(Workout.id, WorkoutEntry)
        .outerjoin(WorkoutEntry, col(WorkoutEntry.workout_id) == col(Workout.id))
        .where(col(Workout.user_id) == user_id, col(Workout.id) == workout_id)
        .order_by(col(WorkoutEntry.position))
    )
    rows = (await session.exec(query)).all()
    if not rows:
        raise RoutineError("That isn't one of your workouts.")
    logged = [entry for _, entry in rows if entry is not None]
    if len(logged) > ENTRIES_MAX:
        raise RoutineError(
            f"It has {len(logged)} exercises: a routine can have at most {ENTRIES_MAX}."
        )
    for entry in logged:
        if len(entry.sets) > SETS_MAX:
            raise RoutineError(
                f"{entry.exercise_name} has {len(entry.sets)} sets: a routine can have at most "
                f"{SETS_MAX} of each exercise."
            )
    given = [
        RoutineEntryIn.model_validate(entry.model_dump(include={"exercise_id", "sets", "note"}))
        for entry in logged
    ]
    before = [
        {
            "exercise_id": str(e.exercise_id),
            "name": e.exercise_name,
            "kind": e.exercise_kind,
            "sets": e.sets,
            "note": e.note,
        }
        for e in logged
    ]
    return given, before


def _name(given: str) -> str:
    name = names.tidy(given)
    if not name:
        raise RoutineError(NO_NAME)
    return name


async def _save(session: AsyncSession, user_id: uuid.UUID, row: Routine) -> RoutinePublic:
    """Store it, each entry with its exercise's name as it is now (one that's deleted keeps what
    it had): what was stored, read before the commit lets the next change in."""
    known = await exercises.by_ids(
        session, user_id, {uuid.UUID(entry["exercise_id"]) for entry in row.entries}
    )
    row.entries = [
        entry | {"name": item.name, "kind": item.kind.value}
        if (item := known.get(uuid.UUID(entry["exercise_id"])))
        else entry
        for entry in row.entries
    ]
    row.updated_at = utcnow()
    session.add(row)
    await session.flush()
    await session.refresh(row)
    saved = (await _public(session, user_id, [row]))[0]
    await session.commit()
    return saved


async def create(
    session: AsyncSession, user_id: uuid.UUID, new: RoutineCreate
) -> tuple[RoutinePublic, bool]:
    """Add one: it, and whether it's new. With a `client_id` the user has stored already (a
    retry), that one is returned as it is and nothing is stored. Raises RoutineError."""
    await locks.hold_user(session, user_id)
    if new.client_id is not None:
        query = select(Routine).where(
            Routine.user_id == user_id, Routine.client_id == new.client_id
        )
        if found := (await session.exec(query)).first():
            return (await _public(session, user_id, [found]))[0], False
    count = select(func.count()).where(col(Routine.user_id) == user_id)
    if (await session.exec(count)).one() >= MAX_PER_USER:
        raise RoutineError(f"You already have {MAX_PER_USER} routines: delete one first.")
    given = new.entries
    before: list[dict[str, Any]] = []
    if new.workout_id is not None:
        given, before = await _from_workout(session, user_id, new.workout_id)
    row = Routine(
        user_id=user_id,
        name=_name(new.name),
        note=names.tidy_text(new.note or ""),
        entries=await _entries(session, user_id, [(uuid.uuid4(), e) for e in given], before),
        client_id=new.client_id,
    )
    return await _save(session, user_id, row), True


async def _to_change(
    session: AsyncSession, user_id: uuid.UUID, routine_id: uuid.UUID
) -> Routine | None:
    """One of the user's own, theirs alone until the transaction ends. Raises RoutineError for
    a built-in one."""
    if routine_id in library():
        raise RoutineError(BUILT_IN)
    await locks.hold_user(session, user_id)
    return await _row(session, user_id, routine_id)


async def update(
    session: AsyncSession, user_id: uuid.UUID, routine_id: uuid.UUID, changes: RoutineUpdate
) -> RoutinePublic | None:
    """Change the fields given; `entries` replaces them all. None: there's no such routine.
    Raises RoutineError."""
    row = await _to_change(session, user_id, routine_id)
    if row is None:
        return None
    name = row.name if changes.name is None else _name(changes.name)
    if changes.entries is not None:
        given = [(uuid.uuid4(), entry) for entry in changes.entries]
        row.entries = await _entries(session, user_id, given, row.entries)
    row.name = name
    if "note" in changes.model_fields_set:
        row.note = names.tidy_text(changes.note or "")
    return await _save(session, user_id, row)


async def remove(session: AsyncSession, user_id: uuid.UUID, routine_id: uuid.UUID) -> bool:
    """Delete it; workouts logged from it stay. False: there's no such routine. Raises
    RoutineError."""
    row = await _to_change(session, user_id, routine_id)
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    return True


# --- One entry at a time (the web app) ----------------------------------------------------


async def add_entry(
    session: AsyncSession,
    user_id: uuid.UUID,
    routine_id: uuid.UUID,
    new: RoutineEntryIn,
    entry_id: uuid.UUID,
) -> bool:
    """Add an entry at the end, as `entry_id`: one the routine has already is a second click,
    and adds nothing. False: there's no such routine. Raises RoutineError."""
    row = await _to_change(session, user_id, routine_id)
    if row is None:
        return False
    if any(entry["id"] == str(entry_id) for entry in row.entries):
        return True
    if len(row.entries) >= ENTRIES_MAX:
        raise RoutineError(f"A routine can have at most {ENTRIES_MAX} exercises.")
    added = await _entries(session, user_id, [(entry_id, new)], row.entries)
    row.entries = row.entries + added
    await _save(session, user_id, row)
    return True


async def change_entry(
    session: AsyncSession,
    user_id: uuid.UUID,
    routine_id: uuid.UUID,
    entry_id: uuid.UUID,
    *,
    sets: list[WorkoutSet] | None = None,
    note: str | None = None,
    up: bool = False,
    drop: bool = False,
) -> bool:
    """Give an entry these sets and this note, move it `up` one, or `drop` it. False: there's
    no such entry. Raises RoutineError."""
    row = await _to_change(session, user_id, routine_id)
    entries = list(row.entries) if row is not None else []
    place = next((i for i, entry in enumerate(entries) if entry["id"] == str(entry_id)), None)
    if row is None or place is None:
        return False
    entry = entries.pop(place)
    if up:
        entries.insert(max(place - 1, 0), entry)
    elif not drop:
        changed = {
            "sets": [s.model_dump(exclude_none=True) for s in sets or []],
            "note": names.tidy_text(note or ""),
        }
        entries.insert(place, entry | changed)
    row.entries = entries
    await _save(session, user_id, row)
    return True
