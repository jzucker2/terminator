"""What logged workouts (services/workouts.py) add up to: volume, sets, reps and time by period,
muscle and exercise, and how each exercise has gone: its best sets and each day's.

Nothing is stored: it's worked out from the sets when it's asked for. An exercise's muscles are
the ones the user has it with now, so changing them changes past totals too.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from operator import attrgetter
from typing import Any, NamedTuple

from sqlalchemy import DateTime, Float, Integer, cast, literal, true, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import ExerciseKind, Muscle
from app.models.strava import Period
from app.models.user import WeekStart
from app.models.workout import (
    ExerciseBest,
    ExerciseDay,
    ExerciseProgress,
    ExerciseTotals,
    MuscleTotals,
    SetSums,
    Workout,
    WorkoutEntry,
    WorkoutSums,
    WorkoutTotals,
    WorkoutTotalsBucket,
)
from app.services import exercises, periods

# Estimates from more reps than this say little about one: they're about endurance.
ONE_REP_MAX_REPS = 12


@dataclass(frozen=True)
class TotalsFilters:
    first: date | None = None  # done on or after
    last: date | None = None  # done on or before
    exercise_id: uuid.UUID | None = None
    muscle: Muscle | None = None  # exercises that work it most


def one_rep_max(reps: int | None, weight_kg: float | None) -> float | None:
    """The most that could be lifted once, estimated from a set (Epley: weight x (1 + reps/30));
    a single is what it was. None without a weight, or from too many reps."""
    if not weight_kg or not reps or reps > ONE_REP_MAX_REPS:
        return None
    return weight_kg if reps == 1 else weight_kg * (1 + reps / 30)


# --- Totals -------------------------------------------------------------------------------


async def totals(
    session: AsyncSession,
    user_id: uuid.UUID,
    period: Period,
    filters: TotalsFilters,
    week_start: str = WeekStart.monday,
) -> WorkoutTotals:
    """Everything logged that matches, summed by period, by muscle and by exercise. Workouts
    with nothing in them aren't counted."""
    where = [col(Workout.user_id) == user_id]
    if filters.first is not None:
        where.append(col(Workout.done_on) >= filters.first)
    if filters.last is not None:
        where.append(col(Workout.done_on) <= filters.last)
    if filters.exercise_id is not None:
        where.append(col(WorkoutEntry.exercise_id) == filters.exercise_id)
    if filters.muscle is not None:
        ids = await exercises.working(session, user_id, filters.muscle)
        where.append(col(WorkoutEntry.exercise_id).in_(ids))
    day = cast(col(Workout.done_on), DateTime)
    # A week that starts on a Sunday can start before the first date there is.
    start = func.greatest(periods.bucket(period, day, week_start), literal(datetime.min))
    one = func.jsonb_array_elements(col(WorkoutEntry.sets)).table_valued("value").lateral("one")
    value = one.c.value
    reps = cast(value.op("->>")("reps"), Integer)
    rows = (
        select(  # type: ignore[call-overload]
            start.label("start"),
            col(WorkoutEntry.exercise_id).label("exercise_id"),
            col(Workout.id).label("workout_id"),
            value.label("value"),
            reps.label("reps"),
            (reps * cast(value.op("->>")("weight_kg"), Float)).label("volume_kg"),
            cast(value.op("->>")("duration_s"), Integer).label("duration_s"),
        )
        .join(WorkoutEntry, col(WorkoutEntry.workout_id) == col(Workout.id))
        .outerjoin(one, true())
        .where(*where)
        .subquery()
    )
    # By period, by exercise and in all, from one read, so they always agree. The column that
    # isn't grouped by comes back null.
    result = await session.exec(
        select(  # type: ignore[call-overload]
            rows.c.start,
            rows.c.exercise_id,
            func.count(func.distinct(rows.c.workout_id)),
            func.count(rows.c.value),
            func.coalesce(func.sum(rows.c.reps), 0),
            func.coalesce(func.sum(rows.c.volume_kg), 0.0),
            func.coalesce(func.sum(rows.c.duration_s), 0),
        ).group_by(func.grouping_sets(tuple_(rows.c.start), tuple_(rows.c.exercise_id), tuple_()))
    )
    total = WorkoutSums(workouts=0, sets=0, reps=0, volume_kg=0.0, duration_s=0)
    buckets, by_exercise = [], {}
    for starts, exercise_id, *sums in result:
        summed = WorkoutSums(**dict(zip(SUMMED, sums, strict=True)))
        if starts is not None:
            buckets.append(WorkoutTotalsBucket(start=starts.date(), **summed.model_dump()))
        elif exercise_id is not None:
            by_exercise[exercise_id] = summed
        else:
            total = summed
    buckets.sort(key=lambda b: b.start)
    known = await exercises.by_ids(session, user_id, by_exercise)
    return WorkoutTotals(
        period=period,
        week_start=WeekStart(week_start).value,
        buckets=buckets,
        total=total,
        muscles=_by_muscle(by_exercise, known, filters.muscle),
        exercises=await _by_exercise(session, user_id, by_exercise, known),
    )


SUMMED = ("workouts", "sets", "reps", "volume_kg", "duration_s")


def _most(sums: SetSums) -> tuple[float, int]:
    return (-sums.volume_kg, -sums.sets)


def _by_muscle(
    done: dict[uuid.UUID, WorkoutSums],
    known: dict[uuid.UUID, Any],
    only: Muscle | None,
) -> list[MuscleTotals]:
    """A deleted exercise's muscles went with it: it's in none."""
    found: dict[Muscle, MuscleTotals] = {}

    def of(muscle: Muscle) -> MuscleTotals:
        return found.setdefault(
            muscle,
            MuscleTotals(muscle=muscle, sets=0, reps=0, volume_kg=0.0, duration_s=0, helped_sets=0),
        )

    for exercise_id, sums in done.items():
        item = known.get(exercise_id)
        if item is None or not sums.sets:
            continue
        for muscle in set(item.muscles):
            row = of(muscle)
            for field in SetSums.model_fields:
                setattr(row, field, getattr(row, field) + getattr(sums, field))
        for muscle in set(item.secondary_muscles) - set(item.muscles):
            of(muscle).helped_sets += sums.sets
    return sorted(
        (row for row in found.values() if only in (None, row.muscle)),
        key=lambda row: (*_most(row), -row.helped_sets, row.muscle),
    )


async def _by_exercise(
    session: AsyncSession,
    user_id: uuid.UUID,
    done: dict[uuid.UUID, WorkoutSums],
    known: dict[uuid.UUID, Any],
) -> list[ExerciseTotals]:
    logged: dict[uuid.UUID, tuple[str, str]] = {}
    if gone := [i for i in done if i not in known]:  # as they were last logged
        result = await session.exec(
            select(WorkoutEntry.exercise_id, WorkoutEntry.exercise_name, WorkoutEntry.exercise_kind)
            .join(Workout, col(Workout.id) == col(WorkoutEntry.workout_id))
            .where(col(Workout.user_id) == user_id, col(WorkoutEntry.exercise_id).in_(gone))
            .ext(distinct_on(col(WorkoutEntry.exercise_id)))
            .order_by(
                col(WorkoutEntry.exercise_id),
                col(Workout.done_on).desc(),
                col(Workout.created_at).desc(),
                col(WorkoutEntry.position).desc(),
            )
        )
        logged = {i: (name, kind) for i, name, kind in result}
    rows = []
    for exercise_id, sums in done.items():
        item = known.get(exercise_id)
        if item is None and exercise_id not in logged:
            continue  # its last entry was removed between the two reads
        name, kind = (item.name, item.kind) if item else logged[exercise_id]
        rows.append(
            ExerciseTotals(
                exercise_id=exercise_id,
                name=name,
                kind=ExerciseKind(kind),
                exercise_deleted=item is None,
                attribution=item.attribution if item else None,
                **sums.model_dump(),
            )
        )
    return sorted(rows, key=lambda row: (*_most(row), row.name.casefold(), row.exercise_id))


# --- One exercise's progress ----------------------------------------------------------------


class _Set(NamedTuple):
    """An ExerciseBest to be, light enough for years of them (they were checked when stored)."""

    done_on: date
    workout_id: uuid.UUID
    reps: int | None
    weight_kg: float | None
    duration_s: int | None
    one_rep_max_kg: float | None


async def progress(
    session: AsyncSession,
    user_id: uuid.UUID,
    exercise_id: uuid.UUID,
    first: date | None = None,
    last: date | None = None,
) -> ExerciseProgress:
    """How an exercise has gone: its best sets and each day's, between the days given."""
    query = (
        select(col(Workout.done_on), col(Workout.id), col(WorkoutEntry.sets))
        .join(WorkoutEntry, col(WorkoutEntry.workout_id) == col(Workout.id))
        .where(col(Workout.user_id) == user_id, col(WorkoutEntry.exercise_id) == exercise_id)
        .order_by(
            col(Workout.done_on),
            col(Workout.created_at),
            col(Workout.id),
            col(WorkoutEntry.position),
        )
    )
    if first is not None:
        query = query.where(col(Workout.done_on) >= first)
    if last is not None:
        query = query.where(col(Workout.done_on) <= last)
    done = [
        _Set(done_on, workout_id, reps, kg, one.get("duration_s"), one_rep_max(reps, kg))
        for done_on, workout_id, sets in await session.exec(query)
        for one in sets
        for reps, kg in ((one.get("reps"), one.get("weight_kg")),)
    ]
    by_day: dict[date, list[_Set]] = defaultdict(list)
    for one in done:
        by_day[one.done_on].append(one)

    def best(value: str, then: str) -> ExerciseBest | None:
        """The highest `value`, then the highest `then`, then the first (max keeps it)."""
        first_by, then_by = attrgetter(value), attrgetter(then)
        found = max(
            (one for one in done if first_by(one)),
            key=lambda one: (first_by(one), then_by(one) or 0),
            default=None,
        )
        return ExerciseBest(**found._asdict()) if found else None

    return ExerciseProgress(
        exercise_id=exercise_id,
        heaviest=best("weight_kg", "reps"),
        one_rep_max=best("one_rep_max_kg", "weight_kg"),
        most_reps=best("reps", "weight_kg"),
        longest=best("duration_s", "weight_kg"),
        days=[_day(done_on, sets) for done_on, sets in by_day.items()],
    )


def _day(done_on: date, sets: list[_Set]) -> ExerciseDay:
    return ExerciseDay(
        done_on=done_on,
        sets=len(sets),
        reps=sum(s.reps or 0 for s in sets),
        volume_kg=sum((s.reps or 0) * (s.weight_kg or 0) for s in sets),
        duration_s=sum(s.duration_s or 0 for s in sets),
        heaviest_kg=max((s.weight_kg for s in sets if s.weight_kg), default=None),
        most_reps=max((s.reps for s in sets if s.reps), default=None),
        longest_s=max((s.duration_s for s in sets if s.duration_s), default=None),
        one_rep_max_kg=max((s.one_rep_max_kg for s in sets if s.one_rep_max_kg), default=None),
    )
