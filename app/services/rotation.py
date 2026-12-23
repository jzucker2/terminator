"""Workout rotation: a cycle of days, each with its workouts (such as "Back & Bis" and
"Planks & Abs" one day, "Chest & Tris" and "Leg Day" the next).

What's next follows what you did, not the calendar. An activity counts as the workout it was
renamed with (its linked preset, `preset_name`); one without a link (renamed before links, or
elsewhere) counts by name: the name shown here, local renames included, ignoring case and
spacing. The rotation day after the last one you did is next, so a missed day shifts the
rotation instead of skipping workouts.

Paused workouts (`RotationRules.paused`) stay in their days but aren't planned: a day shows only
its other workouts, and a day whose workouts are all paused is skipped when picking what's next.
Dates already done still count as the days they were, paused workouts included.

A date counts as a rotation day when any of that day's workouts was done on it. A workout can be
in only one day, so a date rarely matches two; when it does, the day with the most workouts done
wins (the earlier day on a tie). Dates are in the caller's `tz`, else the user's time zone (or
the server's TIMEZONE), as for weekly totals.

A workout can have a routine (services/routines.py) to do it by. The link follows the preset's
name (`presets.key`), since presets are only names: a renamed one needs its routine picked again,
and one that's removed keeps its link, unused, in case it's back. A link to a routine that's
deleted is never shown. They're the user's, not the rotation's: clearing it keeps them.
"""

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date, datetime, time, timedelta, tzinfo

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.models import StravaActivity, User
from app.models.rotation import (
    RotationActivity,
    RotationDay,
    RotationRoutine,
    RotationRules,
    RotationStatus,
)
from app.models.strava import garmin_attribution, is_generic_name
from app.services import locks, presets, routines

MAX_DAYS = 7
MAX_WORKOUTS = 10  # per day
# How far back to look for the last rotation day you did. Longer than any break worth
# remembering: after it, the rotation starts again from its first day.
LOOKBACK_DAYS = 60
MAX_LINKS = 2000  # with routines, more than anyone's presets: past it, unused ones go


class RotationError(ValueError):
    """Rules that can't be saved as given."""


def rules(user: User) -> RotationRules:
    """The rotation, without its workouts' routines (`rules_with_routines`)."""
    stored = user.workout_rotation or {}
    return RotationRules(
        days=[list(day) for day in stored.get("days", [])],
        show_on_home=stored.get("show_on_home", True),
        paused=list(stored.get("paused", [])),
    )


def _key(name: str) -> str:
    return presets.key(name)


def _workout_key(activity: StravaActivity) -> str:
    """The workout an activity counts as: its linked preset, or else its name."""
    return _key(activity.preset_name or activity.local_name or activity.name or "")


def choices(user: User) -> list[tuple[str, str | None]]:
    """What a rotation can hold, as (workout, sport type): the user's name presets, by sport
    type, then anything already in the rotation that no longer is one (sport type None)."""
    found: dict[str, tuple[str, str | None]] = {}
    for sport, names in presets.presets(user).items():
        for name in names:
            found.setdefault(_key(name), (name, sport))
    for day in rules(user).days:
        for name in day:
            found.setdefault(_key(name), (name, None))
    return list(found.values())


def clean_days(days: Iterable[Iterable[str]], allowed: Iterable[str]) -> list[list[str]]:
    """Each day's workouts trimmed, without repeats and spelled as in `allowed` (the only names
    it may hold); empty days dropped. Raises RotationError."""
    spelling = {_key(name): name for name in allowed}
    cleaned: list[list[str]] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for names in days:
        try:
            tidy = presets.clean(names)
        except presets.PresetError as error:
            raise RotationError(str(error)) from None
        firsts: dict[str, str] = {}  # repeats within a day (in any case) dropped, first kept
        for name in tidy:
            firsts.setdefault(_key(name), name)
        day = list(firsts.values())
        if not day:
            continue
        if len(day) > MAX_WORKOUTS:
            raise RotationError(f"At most {MAX_WORKOUTS} workouts a day.")
        for name in day:
            if _key(name) in seen:
                raise RotationError(f"{name} is in more than one day: put each workout in one.")
            seen.add(_key(name))
            if _key(name) not in spelling:
                unknown.append(name)
        cleaned.append([spelling.get(_key(name), name) for name in day])
    if len(cleaned) == 1:
        raise RotationError("A rotation needs at least two days.")
    if len(cleaned) > MAX_DAYS:
        raise RotationError(f"A rotation can have at most {MAX_DAYS} days.")
    if unknown:
        # Workouts are matched to activities by name, so only names you give activities (your
        # name presets) make sense here.
        raise RotationError(
            f"Not one of your name presets: {', '.join(unknown)}. Add them in Settings first."
        )
    return cleaned


def days_from_choices(workouts: Sequence[str], day_numbers: Sequence[str]) -> list[list[str]]:
    """The GUI's form: a day number ("" for none) for each workout, in the order shown."""
    days: list[list[str]] = [[] for _ in range(MAX_DAYS)]
    for workout, number in zip(workouts, day_numbers, strict=False):
        if not number:
            continue
        if not number.isdigit() or not 1 <= int(number) <= MAX_DAYS:
            raise RotationError("Choose a day for each workout from the list.")
        days[int(number) - 1].append(workout)
    while days and not days[-1]:
        days.pop()
    if gaps := [str(n) for n, day in enumerate(days, 1) if not day]:
        raise RotationError(f"Day {', '.join(gaps)} has no workouts: number the days in order.")
    return days


def _preset_keys(user: User) -> set[str]:
    """The user's presets now. Not `choices`, which has old ones still in the rotation too."""
    return {_key(name) for name in presets.ordered(user)}


async def _links(session: AsyncSession, user: User) -> dict[str, tuple[uuid.UUID, str]]:
    """The id and name of the routine for each workout's key, for presets and routines there
    still are."""
    current = _preset_keys(user)
    stored = {k: link for k, link in (user.preset_routines or {}).items() if k in current}
    if not stored:
        return {}
    by_source = await routines.choices(session, user.id)
    there = {str(key): (key, name) for found in by_source.values() for key, name in found}
    return {workout: there[link] for workout, link in stored.items() if link in there}


async def routine_for(
    session: AsyncSession, user: User, activity: StravaActivity
) -> uuid.UUID | None:
    """The routine of the workout an activity counts as, if it has one."""
    link = (await _links(session, user)).get(_workout_key(activity))
    return link[0] if link else None


async def rules_with_routines(session: AsyncSession, user: User) -> RotationRules:
    links = await _links(session, user)
    found = rules(user)
    names = [name for name in presets.ordered(user) if _key(name) in links]
    found.routines = {name: links[_key(name)][0] for name in names}
    return found


async def _new_links(
    session: AsyncSession,
    user: User,
    given: Mapping[str, uuid.UUID],
    offered: Collection[str] | None,
) -> dict[str, str]:
    """What to store for these: they replace the links of the user's presets (only of those
    `offered`, if given), and the rest stay, those of names that are no longer presets as long
    as there's room. Raises RotationError."""
    stored = user.preset_routines or {}
    known = _preset_keys(user)
    by_source = await routines.choices(session, user.id)
    there = {str(key) for found in by_source.values() for key, _ in found}
    links = {}
    for name, routine_id in given.items():
        key, link = _key(name), str(routine_id)
        if stored.get(key) != link:  # one sent back as it was is fine, whatever's gone since
            if key not in known:
                raise RotationError(f"Not one of your name presets: {name}.")
            if link not in there:
                raise RotationError(f"The routine for {name} isn't there any more: pick another.")
        links[key] = link
    replaced = known if offered is None else known & {_key(name) for name in offered}
    every = {key: link for key, link in stored.items() if key not in replaced} | links
    # The presets there are first, then what was sent, so only unused ones are ever dropped.
    first = sorted(every, key=lambda key: (key not in known, key not in links))
    return {key: every[key] for key in first[:MAX_LINKS]}


async def set_rules(
    session: AsyncSession,
    user: User,
    new: RotationRules,
    offered: Collection[str] | None = None,
) -> RotationRules:
    """Replace the rotation, and the workouts' routines if they're given. No days removes the
    rotation. `offered`: the workouts whose routine could be picked, when that may not be all
    (a page opened a while ago); the others keep theirs. Raises RotationError."""
    await locks.hold_user(session, user.id)
    await session.refresh(user, ["name_presets", "workout_rotation", "preset_routines"])
    if new.routines is not None:
        links = await _new_links(session, user, new.routines, offered)
    days = clean_days(new.days, (name for name, _sport in choices(user)))
    in_days = {_key(name): name for day in days for name in day}
    paused = list({_key(n): in_days[_key(n)] for n in new.paused if _key(n) in in_days}.values())
    user.workout_rotation = (
        {"days": days, "show_on_home": new.show_on_home, "paused": paused} if days else None
    )
    if new.routines is not None:
        user.preset_routines = links or None
    session.add(user)
    await session.commit()
    return await rules_with_routines(session, user)


async def clear(session: AsyncSession, user: User) -> None:
    """Remove the rotation (its days and the home page setting). Workouts keep their routines."""
    user.workout_rotation = None
    session.add(user)
    await session.commit()


def _rotation_day(days: Sequence[Sequence[str]], done: set[str]) -> int | None:
    """Index of the rotation day these workout keys make a date, or None."""
    best, best_count = None, 0
    for index, day in enumerate(days):
        count = sum(_key(name) in done for name in day)
        if count > best_count:
            best, best_count = index, count
    return best


def _day(
    on: date,
    index: int | None,
    days: Sequence[Sequence[str]],
    activities: Sequence[StravaActivity],
    links: Mapping[str, tuple[uuid.UUID, str]],
) -> RotationDay:
    planned = list(days[index]) if index is not None else []
    # Only this date's rotation day's workouts: an activity that's another day's workout is
    # listed with the rest ("Also"), not dropped.
    planned_by_key = {_key(w): w for w in planned}
    done_keys = {_workout_key(a) for a in activities}
    return RotationDay(
        date=on,
        rotation_day=None if index is None else index + 1,
        workouts=planned,
        done=[w for w in planned if _key(w) in done_keys],
        remaining=[w for w in planned if _key(w) not in done_keys],
        activities=[
            RotationActivity(
                id=a.id,
                name=a.local_name or a.name,
                sport_type=a.sport_type,
                start_date=a.start_date,
                workout=planned_by_key.get(_workout_key(a)),
                preset_name=a.preset_name,
                generic_name=is_generic_name(a.local_name or a.name),
                attribution=garmin_attribution(a.device_name),
            )
            for a in activities
        ],
        routines=[
            RotationRoutine(workout=w, routine_id=links[_key(w)][0], name=links[_key(w)][1])
            for w in planned
            if _key(w) in links
        ],
    )


async def status(
    session: AsyncSession, user: User, today: date | None = None, tz: tzinfo | None = None
) -> RotationStatus:
    """The rotation's yesterday, today and tomorrow, with days in `tz` (GET /rotation and
    GET /home pass the caller's `tz`), else the user's time zone (or the server's TIMEZONE)."""
    tz = tz or server_time.zone(user.time_zone)
    today = today or server_time.now().astimezone(tz).date()
    current = rules(user)
    days = current.days
    links = await _links(session, user) if days else {}
    paused = {_key(name) for name in current.paused}
    # Each day's workouts that aren't paused; an empty one is skipped.
    planned = [[name for name in day if _key(name) not in paused] for day in days]
    since = datetime.combine(today - timedelta(days=LOOKBACK_DAYS), time(), tz)
    until = datetime.combine(today + timedelta(days=1), time(), tz)
    rows = await session.exec(
        select(StravaActivity)
        .where(
            col(StravaActivity.user_id) == user.id,
            col(StravaActivity.start_date) >= since,
            col(StravaActivity.start_date) < until,
        )
        .order_by(col(StravaActivity.start_date), col(StravaActivity.id))
    )
    by_date: dict[date, list[StravaActivity]] = {}
    for activity in rows:
        if activity.start_date is not None:
            by_date.setdefault(activity.start_date.astimezone(tz).date(), []).append(activity)

    def index_on(on: date) -> int | None:
        keys = {_workout_key(a) for a in by_date.get(on, [])}
        return _rotation_day(days, keys)

    def after(index: int | None) -> int | None:
        """The next day with workouts not paused (the first such day for None), or None."""
        start = -1 if index is None else index
        for step in range(1, len(days) + 1):
            if planned[(start + step) % len(days)]:
                return (start + step) % len(days)
        return None

    yesterday = today - timedelta(days=1)
    today_index = tomorrow_index = None
    if days:
        today_index = index_on(today)
        if today_index is None:
            # Not started yet: the day after the last one done (the first day if none was).
            done_before = (index_on(d) for d in sorted(by_date, reverse=True) if d < today)
            today_index = after(next((i for i in done_before if i is not None), None))
        if today_index is not None:
            tomorrow_index = after(today_index)

    def show(on: date, index: int | None) -> RotationDay:
        return _day(on, index, planned, by_date.get(on, []), links)

    return RotationStatus(
        days=days,
        paused=current.paused,
        yesterday=show(yesterday, index_on(yesterday)),
        today=show(today, today_index),
        tomorrow=show(today + timedelta(days=1), tomorrow_index),
    )
