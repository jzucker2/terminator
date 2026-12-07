"""Read stored activities from Postgres. Never calls Strava; only returns what's been synced."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Activity
from app.models.strava import ActivityPage, ActivityPublic


@dataclass(frozen=True)
class ActivityFilters:
    sport_type: str | None = None
    # Bounds on start_date: `after` is inclusive, `before` exclusive. Naive values are UTC.
    after: datetime | None = None
    before: datetime | None = None


def _utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def list_activities(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int,
    offset: int,
    filters: ActivityFilters | None = None,
) -> ActivityPage:
    """A page of the user's activities, newest first."""
    filters = filters or ActivityFilters()
    query = select(Activity).where(Activity.user_id == user_id)
    if filters.sport_type:
        query = query.where(Activity.sport_type == filters.sport_type)
    if after := _utc(filters.after):
        query = query.where(col(Activity.start_date) >= after)
    if before := _utc(filters.before):
        query = query.where(col(Activity.start_date) < before)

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


async def get_activity(
    session: AsyncSession, user_id: uuid.UUID, activity_id: uuid.UUID
) -> Activity | None:
    activity = await session.get(Activity, activity_id)
    if activity is None or activity.user_id != user_id:
        return None
    return activity
