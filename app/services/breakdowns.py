"""An activity's breakdowns, all from its full details: laps and splits (read from `raw` as
Strava sent them) and best efforts (Strava's fastest 400m, 1K, mile, 5K, ... inside a run,
stored in their own table by `strava.store_best_efforts`), and records (your fastest best
efforts per distance). Never calls Strava."""

import dataclasses
import uuid
from dataclasses import dataclass
from datetime import tzinfo
from typing import Any

from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import StravaActivity, StravaBestEffort
from app.models.strava import (
    ActivityRecords,
    BestEffortPublic,
    DistanceRecords,
    RecordEffort,
    garmin_attribution,
)
from app.services import activities, sports

# How many efforts per distance a records request may ask for.
TOP_MAX = 10
TOP_DEFAULT = 3
# The years the Records page offers and takes (Strava began in 2009; the cap keeps year + 1 a
# valid date).
YEAR_MIN, YEAR_MAX = 1970, 2999
# The sport types that have best efforts (Strava gives them for runs only).
RUN_TYPES = sports.sport_types_for("Running")


@dataclass(frozen=True)
class Segment:
    """A lap or a split, as the activity page shows it."""

    number: int  # from 1
    name: str | None  # a lap's ("Lap 1"); None for splits
    distance_m: float | None
    elapsed_time_s: int | None
    moving_time_s: int | None
    elevation_m: float | None  # a lap's gain, or a split's difference (may be negative)
    average_heartrate: float | None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _seconds(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else round(number)


def _segments(entries: Any, elevation_key: str, named: bool) -> list[Segment]:
    if not isinstance(entries, list):
        return []
    found = [e for e in entries if isinstance(e, dict)]
    return [
        Segment(
            number=i,
            name=str(e["name"]) if named and e.get("name") else None,
            distance_m=_number(e.get("distance")),
            elapsed_time_s=_seconds(e.get("elapsed_time")),
            moving_time_s=_seconds(e.get("moving_time")),
            elevation_m=_number(e.get(elevation_key)),
            average_heartrate=_number(e.get("average_heartrate")),
        )
        for i, e in enumerate(found, start=1)
    ]


def laps(raw: dict[str, Any]) -> list[Segment]:
    """The activity's laps, in order: none unless there are two or more (one lap is the whole
    activity)."""
    found = _segments(raw.get("laps"), "total_elevation_gain", named=True)
    return found if len(found) > 1 else []


def splits(raw: dict[str, Any], imperial: bool) -> list[Segment]:
    """Per kilometre (Strava's `splits_metric`) or per mile (`splits_standard`) by the user's
    units, in order: none unless there are two or more. The last is usually a part."""
    key = "splits_standard" if imperial else "splits_metric"
    found = _segments(raw.get(key), "elevation_difference", named=False)
    return found if len(found) > 1 else []


def _public(e: StravaBestEffort) -> BestEffortPublic:
    return BestEffortPublic(
        name=e.name,
        distance_m=e.distance_m,
        elapsed_time_s=e.elapsed_time_s,
        moving_time_s=e.moving_time_s,
        pr_rank=e.pr_rank,
    )


async def for_activity(session: AsyncSession, activity_id: uuid.UUID) -> list[BestEffortPublic]:
    """The activity's best efforts, shortest distance first (the caller checks it's theirs)."""
    rows = await session.exec(
        select(StravaBestEffort)
        .where(col(StravaBestEffort.activity_id) == activity_id)
        .order_by(col(StravaBestEffort.distance_m), col(StravaBestEffort.name))
    )
    return [_public(e) for e in rows]


async def records(
    session: AsyncSession,
    user_id: uuid.UUID,
    tz: tzinfo,
    filters: activities.ActivityFilters | None = None,
    top: int = TOP_DEFAULT,
) -> ActivityRecords:
    """The user's `top` fastest best efforts per distance among their activities matching
    `filters` (fastest first; a tie goes to the earlier run), distances shortest first, and the
    years with any (`record_years`, in `tz`, the user's zone)."""
    top = max(1, min(top, TOP_MAX))
    where = activities.conditions(user_id, filters or activities.ActivityFilters())
    rank = (
        func.row_number()
        .over(
            partition_by=col(StravaBestEffort.name),
            order_by=(
                col(StravaBestEffort.elapsed_time_s),
                col(StravaActivity.start_date),
                col(StravaBestEffort.id),
            ),
        )
        .label("rank")
    )
    ranked = (
        select(col(StravaBestEffort.id).label("id"), rank)
        .join(StravaActivity, col(StravaActivity.id) == col(StravaBestEffort.activity_id))
        .where(*where, col(StravaActivity.start_date).is_not(None))
        .subquery()
    )
    rows = await session.exec(
        select(StravaBestEffort, StravaActivity)
        .join(ranked, ranked.c.id == col(StravaBestEffort.id))
        .join(StravaActivity, col(StravaActivity.id) == col(StravaBestEffort.activity_id))
        .where(ranked.c.rank <= top)
        .order_by(col(StravaBestEffort.distance_m), col(StravaBestEffort.name), ranked.c.rank)
    )
    distances: dict[str, DistanceRecords] = {}
    devices: set[str] = set()
    for effort, activity in rows:
        group = distances.get(effort.name)
        if group is None:
            group = distances[effort.name] = DistanceRecords(
                name=effort.name, distance_m=effort.distance_m, efforts=[]
            )
        attribution = garmin_attribution(activity.device_name)
        if attribution:
            devices.add(attribution)
        assert activity.start_date is not None  # the query asks for one
        group.efforts.append(
            RecordEffort(
                **_public(effort).model_dump(),
                activity_id=activity.id,
                activity_name=activity.local_name or activity.name or None,
                start_date=activity.start_date,
                sport_type=activity.sport_type,
                attribution=attribution,
            )
        )
    return ActivityRecords(
        distances=list(distances.values()),
        runs_without_details=await _runs_without_details(session, user_id, filters),
        garmin_devices=sorted(devices),
        years=await record_years(session, user_id, tz),
    )


async def _runs_without_details(
    session: AsyncSession, user_id: uuid.UUID, filters: activities.ActivityFilters | None
) -> int:
    """Runs among those `filters` match whose full details (and so best efforts) aren't
    stored, or are outdated: what the activities list shows with `details=false` and runs."""
    if filters is not None and filters.details:
        return 0  # only runs with their details asked for
    narrowed = dataclasses.replace(
        filters or activities.ActivityFilters(),
        sport_types=tuple(
            t
            for t in RUN_TYPES
            if not filters or not filters.sport_types or t in filters.sport_types
        ),
        details=False,
    )
    if not narrowed.sport_types:
        return 0
    count = await session.exec(
        select(func.count())
        .select_from(StravaActivity)
        .where(*activities.conditions(user_id, narrowed))
    )
    return int(count.one())


async def record_years(session: AsyncSession, user_id: uuid.UUID, tz: tzinfo) -> list[int]:
    """The years (in `tz`, the user's zone) of the user's runs with best efforts, newest first:
    the periods the Records page offers besides all time (only YEAR_MIN to YEAR_MAX, which it
    takes)."""
    year = func.extract("year", func.timezone(str(tz), col(StravaActivity.start_date)))
    found = await session.exec(
        select(year)
        .select_from(StravaBestEffort)
        .join(StravaActivity, col(StravaActivity.id) == col(StravaBestEffort.activity_id))
        .where(col(StravaActivity.user_id) == user_id, col(StravaActivity.start_date).is_not(None))
        .distinct()
    )
    return sorted((int(y) for y in found if YEAR_MIN <= y <= YEAR_MAX), reverse=True)
