"""Read stored activities from Postgres. Never calls Strava; only returns what's been synced."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, or_
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.time import with_server_tz
from app.models import Activity
from app.models.strava import ActivityCount, ActivityPage, ActivityPublic

# Key for activities with no sport type in ActivityCount.by_sport_type.
UNKNOWN_SPORT = "unknown"


@dataclass(frozen=True)
class ActivityFilters:
    # Any of these sport types (exact match). "unknown" matches activities with none.
    # Empty means all.
    sport_types: tuple[str, ...] = ()
    # Bounds on start_date: `after` is inclusive, `before` exclusive. Naive values use TIMEZONE.
    after: datetime | None = None
    before: datetime | None = None
    # Strava's flags. None means either.
    commute: bool | None = None
    trainer: bool | None = None
    manual: bool | None = None
    private: bool | None = None


def _conditions(user_id: uuid.UUID, f: ActivityFilters) -> list[ColumnElement[bool]]:
    conds: list[ColumnElement[bool]] = [col(Activity.user_id) == user_id]
    if f.sport_types:
        named = [s for s in f.sport_types if s != UNKNOWN_SPORT]
        matches: list[ColumnElement[bool]] = []
        if named:
            matches.append(col(Activity.sport_type).in_(named))
        if UNKNOWN_SPORT in f.sport_types:
            # The same rows count_activities groups under "unknown": no sport type at all.
            matches.append(col(Activity.sport_type).is_(None))
            matches.append(col(Activity.sport_type) == "")
        conds.append(or_(*matches))
    if after := with_server_tz(f.after):
        conds.append(col(Activity.start_date) >= after)
    if before := with_server_tz(f.before):
        conds.append(col(Activity.start_date) < before)
    for column, wanted in (
        (Activity.commute, f.commute),
        (Activity.trainer, f.trainer),
        (Activity.manual, f.manual),
        (Activity.private, f.private),
    ):
        if wanted is not None:
            conds.append(col(column).is_(wanted))
    return conds


async def list_activities(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int,
    offset: int,
    filters: ActivityFilters | None = None,
) -> ActivityPage:
    """A page of the user's activities, newest first."""
    query = select(Activity).where(*_conditions(user_id, filters or ActivityFilters()))
    total = (await session.exec(select(func.count()).select_from(query.subquery()))).one()
    rows = await session.exec(
        # id breaks ties so offset pagination is stable; NULL dates go last, not first.
        query.order_by(col(Activity.start_date).desc().nulls_last(), col(Activity.id))
        .limit(limit)
        .offset(offset)
    )
    return ActivityPage(
        items=[ActivityPublic.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def count_activities(
    session: AsyncSession, user_id: uuid.UUID, filters: ActivityFilters | None = None
) -> ActivityCount:
    """How many of the user's activities match, in total and per sport type."""
    rows = await session.exec(
        select(Activity.sport_type, func.count())
        .where(*_conditions(user_id, filters or ActivityFilters()))
        .group_by(col(Activity.sport_type))
    )
    by_sport: dict[str, int] = {}
    for sport, n in rows:
        key = sport or UNKNOWN_SPORT
        by_sport[key] = by_sport.get(key, 0) + n
    # Largest first, then by name, so the order is stable.
    ordered = dict(sorted(by_sport.items(), key=lambda kv: (-kv[1], kv[0])))
    return ActivityCount(count=sum(ordered.values()), by_sport_type=ordered)


async def get_activity(
    session: AsyncSession, user_id: uuid.UUID, activity_id: uuid.UUID
) -> Activity | None:
    activity = await session.get(Activity, activity_id)
    if activity is None or activity.user_id != user_id:
        return None
    return activity
