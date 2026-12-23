"""Exercises and yoga poses: the built-in library with each user's own (shared by the API and
the GUI).

A user sees the library (services/exercise_library.py) and what they added. Changing a library
item stores their version of it, which they see in its place, under the same id: anything that
refers to it stays right whether or not it's been changed. Deleting that version brings the
library's back.
"""

import re
import unicodedata
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import (
    CATEGORIES,
    LINE_MAX,
    Equipment,
    Exercise,
    ExerciseCategory,
    ExerciseCreate,
    ExerciseKind,
    ExerciseLevel,
    ExerciseList,
    ExercisePublic,
    ExerciseSource,
    ExerciseUpdate,
    Muscle,
)
from app.services import locks, names, paging
from app.services.exercise_library import library

MAX_PER_USER = 500  # added and changed together
LINE_FIELDS = ("alt_names", "cues", "modifications", "avoid_if")
MUSCLE_FIELDS = ("muscles", "secondary_muscles")
CONTENT = tuple(ExerciseUpdate.model_fields)  # what a user can change

# An entry of a workout or a routine: its exercise's id, its sets as stored, and its note.
Entry = tuple[uuid.UUID, list[dict[str, Any]], str | None]


class ExerciseError(ValueError):
    """Something that can't be saved as given."""


def _too_many() -> ExerciseError:
    return ExerciseError(
        f"You already have {MAX_PER_USER} exercises and poses added or changed: delete one first."
    )


@dataclass(frozen=True)
class ExerciseFilters:
    q: str = ""
    kind: ExerciseKind | None = None
    category: ExerciseCategory | None = None
    muscle: Muscle | None = None  # worked most, or helping
    equipment: Equipment | None = None
    level: ExerciseLevel | None = None
    source: ExerciseSource | None = None


def _public(row: Exercise) -> ExercisePublic:
    original = library().get(row.library_id) if row.library_id else None
    return ExercisePublic.model_validate(
        row.model_dump(include={*CONTENT, "kind", "client_id"})
        | {
            "id": row.library_id or row.id,
            "source": ExerciseSource.customized if original else ExerciseSource.own,
            "attribution": original.attribution if original else None,
        }
    )


# --- Finding ------------------------------------------------------------------------------


@lru_cache(maxsize=8192)
def _plain(text: str) -> str:
    """Lowercase words without accents or punctuation: "Push-Up" and "Śavāsana" are found as
    "push up" and "savasana"."""
    letters = unicodedata.normalize("NFKD", text).lower()
    letters = "".join(c for c in letters if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w]+", " ", re.sub("['\u2019]", "", letters)).split())


WORST_RANK = 3  # of a match


def _rank(item: ExercisePublic, wanted: str) -> int | None:
    """How well it matches a search (lower is better), or None: every word must be in its
    names, however they're joined ("pushup" finds "Push-Up")."""
    name = _plain(item.name)
    if name == wanted:
        return 0
    if name.startswith(wanted):
        return 1
    text = " ".join([name, _plain(item.sanskrit or ""), *map(_plain, item.alt_names)])
    joined = text.replace(" ", "")
    if all(w in name for w in wanted.split()):
        return 2
    if all(w in text or w in joined for w in wanted.split()):
        return WORST_RANK
    return WORST_RANK if wanted.replace(" ", "") in joined else None


def _after(cursor: str, *, searching: bool) -> tuple[int, str, str]:
    """The rank, plain name and id a page ended with. Raises paging.CursorError."""
    rank, name, item_id = paging.decode_key("exercises", cursor, int, str, str)
    paging.key_id(item_id)
    if not 0 <= rank <= (WORST_RANK if searching else 0):
        raise paging.CursorError("not a cursor")
    return rank, name, item_id


def _matches(item: ExercisePublic, f: ExerciseFilters) -> bool:
    return (
        (f.kind is None or item.kind == f.kind)
        and (f.category is None or item.category == f.category)
        and (f.muscle is None or f.muscle in item.muscles or f.muscle in item.secondary_muscles)
        and (f.equipment is None or item.equipment == f.equipment)
        and (f.level is None or item.level == f.level)
        and (f.source is None or item.source == f.source)
    )


async def _all(session: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, ExercisePublic]:
    """Everything the user sees, by id: the library with their versions in place, and theirs."""
    rows = await session.exec(select(Exercise).where(col(Exercise.user_id) == user_id))
    return library() | {item.id: item for item in map(_public, rows)}


async def find(
    session: AsyncSession,
    user_id: uuid.UUID,
    filters: ExerciseFilters,
    limit: int,
    offset: int = 0,
    *,
    last_page: bool = False,
    cursor: str | None = None,
) -> ExerciseList:
    """What matches, by name; with a search, the closest names first. From `offset`, or right
    after `cursor` (a page's `next_cursor`; raises paging.CursorError for one it didn't give).
    `last_page`: past the end, give the last page (of `limit`) instead of nothing."""
    wanted = _plain(filters.q)
    after = _after(cursor, searching=bool(wanted)) if cursor is not None else None
    if filters.q.strip() and not wanted:
        return ExerciseList(total=0, items=[])  # nothing but punctuation
    found = []
    for item in (await _all(session, user_id)).values():
        if not _matches(item, filters):
            continue
        rank = _rank(item, wanted) if wanted else 0
        if rank is not None:
            found.append((rank, _plain(item.name), str(item.id), item))
    found.sort(key=lambda entry: entry[:3])
    if last_page and found:
        offset = min(offset, (len(found) - 1) // limit * limit)
    if after is not None:
        offset = sum(entry[:3] <= after for entry in found)
    page = found[offset : offset + limit]
    more = page and len(found) > offset + limit
    return ExerciseList(
        total=len(found),
        items=[entry[3] for entry in page],
        next_cursor=paging.encode_key("exercises", *page[-1][:3]) if more else None,
    )


async def _row(session: AsyncSession, user_id: uuid.UUID, item_id: uuid.UUID) -> Exercise | None:
    """What's stored for the item with this (public) id: theirs, or their version of the
    library's. As it is now, even if this session read it before (a change waits its turn)."""
    column = Exercise.library_id if item_id in library() else Exercise.id
    query = select(Exercise).where(col(Exercise.user_id) == user_id, col(column) == item_id)
    query = query.execution_options(populate_existing=True)
    return (await session.exec(query)).first()


async def get(
    session: AsyncSession, user_id: uuid.UUID, item_id: uuid.UUID
) -> ExercisePublic | None:
    row = await _row(session, user_id, item_id)
    return _public(row) if row is not None else library().get(item_id)


async def by_ids(
    session: AsyncSession, user_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, ExercisePublic]:
    """Those of these the user has, by id, as they have them now."""
    if not ids:
        return {}
    items = library()
    found = {item_id: items[item_id] for item_id in ids if item_id in items}
    rows = await session.exec(
        select(Exercise)
        .where(col(Exercise.user_id) == user_id)
        .where(col(Exercise.id).in_(ids) | col(Exercise.library_id).in_(ids))
        .execution_options(populate_existing=True)
    )
    return found | {item.id: item for item in map(_public, rows) if item.id in ids}


async def own_names(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[uuid.UUID, str]]:
    """The id and name of each they added or renamed: with the library, what every exercise in
    their workouts and routines is called."""
    known_by = func.coalesce(col(Exercise.library_id), col(Exercise.id))
    query = select(known_by, Exercise.name).where(col(Exercise.user_id) == user_id)
    rows = await session.exec(query.order_by(known_by))
    came = library()
    return [(key, name) for key, name in rows if key not in came or came[key].name != name]


async def stamps(session: AsyncSession, user_id: uuid.UUID) -> list[tuple[uuid.UUID, datetime]]:
    """Each row of theirs, with when it last changed."""
    query = select(Exercise.id, Exercise.updated_at).where(col(Exercise.user_id) == user_id)
    return list(await session.exec(query.order_by(col(Exercise.id))))


async def changed_since(
    session: AsyncSession, user_id: uuid.UUID, after: datetime
) -> list[uuid.UUID]:
    """The ids of those they added or changed after a time."""
    query = select(func.coalesce(col(Exercise.library_id), col(Exercise.id)))
    query = query.where(col(Exercise.user_id) == user_id, col(Exercise.updated_at) > after)
    return list(await session.exec(query))


async def working(session: AsyncSession, user_id: uuid.UUID, muscle: Muscle) -> list[uuid.UUID]:
    """The ids of those that work a muscle most, as the user has them."""
    return [i for i, item in (await _all(session, user_id)).items() if muscle in item.muscles]


def same_entries(given: Sequence[Entry], before: Sequence[Entry]) -> dict[int, int]:
    """Which of the entries a workout or a routine had (`before`) each of those given for it is,
    by place, for the names kept with them: two of one deleted exercise may have different ones.
    They come without ids, so first those unchanged where they were, then those unchanged but
    moved, then the rest of the same exercise in order. More of an exercise than it had are new:
    they aren't here."""
    found = {
        place: place
        for place, (new, old) in enumerate(zip(given, before, strict=False))
        if new == old
    }
    left = [place for place in range(len(before)) if place not in found]
    for exactly in (True, False):
        for place, new in enumerate(given):
            if place in found:
                continue
            for was in left:
                if new == before[was] if exactly else new[0] == before[was][0]:
                    found[place] = was
                    left.remove(was)
                    break
    return found


# --- Changing -----------------------------------------------------------------------------


def _clean(kind: ExerciseKind, values: dict[str, Any]) -> dict[str, Any]:
    """The whole item as it's stored. Raises ExerciseError."""
    cleaned = dict(values)
    cleaned["name"] = names.tidy(values["name"] or "")
    if not cleaned["name"]:
        raise ExerciseError("Give it a name.")
    for field in ("sanskrit", "breath", "gaze"):
        cleaned[field] = names.tidy(values[field] or "") or None
    cleaned["description"] = names.tidy_text(values["description"] or "")
    for field in LINE_FIELDS:
        lines = [line for v in values[field] or [] if (line := names.tidy(v))]
        if any(len(line) > LINE_MAX for line in lines):
            raise ExerciseError(f"Each line can have at most {LINE_MAX} characters.")
        cleaned[field] = lines
    main = list(dict.fromkeys(values["muscles"] or []))
    cleaned["muscles"] = main
    cleaned["secondary_muscles"] = [
        m for m in dict.fromkeys(values["secondary_muscles"] or []) if m not in main
    ]
    category = values["category"]
    if category is not None and category not in CATEGORIES[kind]:
        allowed = ", ".join(CATEGORIES[kind])
        raise ExerciseError(f"The category of this kind is one of: {allowed}.")
    return cleaned


async def _count(session: AsyncSession, user_id: uuid.UUID) -> int:
    query = select(func.count()).where(col(Exercise.user_id) == user_id)
    return (await session.exec(query)).one()


async def _by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str | None
) -> Exercise | None:
    if client_id is None:
        return None
    query = select(Exercise).where(Exercise.user_id == user_id, Exercise.client_id == client_id)
    return (await session.exec(query)).first()


async def create(
    session: AsyncSession, user_id: uuid.UUID, new: ExerciseCreate
) -> tuple[ExercisePublic, bool]:
    """Add one of their own: it, and whether it's new. With a `client_id` they've stored
    already (a retry whose answer was lost), that one is returned as it is, whatever the rest
    of the request says, and nothing is stored. Raises ExerciseError."""
    await locks.hold_user(session, user_id)  # two copies at once, or two at the limit
    if found := await _by_client_id(session, user_id, new.client_id):
        return _public(found), False
    values = _clean(new.kind, new.model_dump(include=set(CONTENT)))
    if await _count(session, user_id) >= MAX_PER_USER:
        raise _too_many()
    row = Exercise(user_id=user_id, kind=new.kind, client_id=new.client_id, **values)
    return await _save(session, row), True


async def _save(session: AsyncSession, row: Exercise) -> ExercisePublic:
    """Store it: what was stored, read before the commit lets the next change (or a delete)
    in."""
    session.add(row)
    await session.flush()
    saved = _public(row)
    await session.commit()
    return saved


async def update(
    session: AsyncSession, user_id: uuid.UUID, item_id: uuid.UUID, changes: ExerciseUpdate
) -> ExercisePublic | None:
    """Change the fields given. A library item's change is stored as the user's version of it,
    with the same id. None: there's no such item. Raises ExerciseError."""
    given = changes.model_dump(exclude_unset=True)
    # One change at a time: each is checked against, and added to, what the last one stored.
    await locks.hold_user(session, user_id)
    row = await _row(session, user_id, item_id)
    if row is None:
        original = library().get(item_id)
        if original is None:
            return None
        came = original.model_dump(include=set(CONTENT))
        values = _clean(original.kind, came | given)
        if values == _clean(original.kind, came):
            return original  # saved as it came: nothing of theirs to keep
        if await _count(session, user_id) >= MAX_PER_USER:
            raise _too_many()
        row = Exercise(user_id=user_id, library_id=item_id, kind=original.kind, **values)
        return await _save(session, row)
    current = {field: getattr(row, field) for field in CONTENT}
    for field, value in _clean(ExerciseKind(row.kind), current | given).items():
        setattr(row, field, value)
    return await _save(session, row)


async def delete(session: AsyncSession, user_id: uuid.UUID, item_id: uuid.UUID) -> bool:
    """Delete one of theirs, or their version of a library item (which is then as it came; one
    they never changed stays as it is). False: there's no such item."""
    await locks.hold_user(session, user_id)
    row = await _row(session, user_id, item_id)
    if row is None:
        return item_id in library()
    await session.delete(row)
    await session.commit()
    return True
