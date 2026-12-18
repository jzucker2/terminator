"""Injuries and their check-ins (shared by the API and the GUI).

An injury is what it is, where on the body, when it started and when it was over; check-ins
record how it was on a date (a pain score from 0 to 10, better, the same or worse, a note). Its
course lists each date with check-ins or activities, so the two can be seen side by side.

Health data: kept only for its user, deleted with the account (the tables cascade from users),
never sent on (outbound webhooks carry activities only) and never in metrics.
"""

import uuid
from datetime import date, datetime, time, timedelta, tzinfo

from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.models import StravaActivity, User
from app.models.injury import (
    CheckInCreate,
    CheckInPublic,
    CourseActivity,
    CourseDay,
    Injury,
    InjuryCheckIn,
    InjuryCreate,
    InjuryDetail,
    InjuryPublic,
    InjuryUpdate,
    blank_to_none,
)
from app.models.strava import garmin_attribution
from app.services import activities
from app.services.activities import ActivityFilters

MAX_PER_USER = 200
MAX_CHECK_INS = 1000  # per injury
# How far back an injury's course shows activities, from its end (or today, or its last
# check-in). Its check-ins are all listed.
COURSE_DAYS = 366


class InjuryError(ValueError):
    """Something that can't be saved as given."""


async def zone(session: AsyncSession, user_id: uuid.UUID) -> tzinfo:
    """The user's time zone (or the server's TIMEZONE), which an injury's dates are in: what's
    today, and which day an activity fell on."""
    user = await session.get(User, user_id)  # loaded already, as a rule: no query
    return server_time.zone(user.time_zone if user is not None else None)


async def today(session: AsyncSession, user_id: uuid.UUID) -> date:
    """Today in the user's time zone (see `zone`)."""
    return server_time.now().astimezone(await zone(session, user_id)).date()


def _check_dates(started_on: date, ended_on: date | None, today: date) -> None:
    if started_on > today:
        raise InjuryError("It can't start after today.")
    if ended_on is not None and ended_on < started_on:
        raise InjuryError("It can't be over before it started.")
    if ended_on is not None and ended_on > today:
        raise InjuryError("It can't be over after today: leave the end blank while it lasts.")


async def _latest(
    session: AsyncSession, injury_ids: list[uuid.UUID]
) -> dict[uuid.UUID, CheckInPublic]:
    """Each injury's latest check-in."""
    if not injury_ids:
        return {}
    rows = await session.exec(
        select(InjuryCheckIn)
        .where(col(InjuryCheckIn.injury_id).in_(injury_ids))
        .ext(distinct_on(col(InjuryCheckIn.injury_id)))
        .order_by(
            col(InjuryCheckIn.injury_id),
            col(InjuryCheckIn.checked_on).desc(),
            col(InjuryCheckIn.created_at).desc(),
        )
    )
    return {row.injury_id: CheckInPublic.model_validate(row) for row in rows}


async def list_injuries(session: AsyncSession, user_id: uuid.UUID) -> list[InjuryPublic]:
    """The user's injuries: current ones first (latest start first), then the rest (latest end
    first)."""
    rows = list(
        await session.exec(
            select(Injury)
            .where(col(Injury.user_id) == user_id)
            .order_by(
                col(Injury.ended_on).desc().nulls_first(),
                col(Injury.started_on).desc(),
                col(Injury.id),
            )
        )
    )
    latest = await _latest(session, [row.id for row in rows])
    return [
        InjuryPublic.model_validate(row, update={"last_check_in": latest.get(row.id)})
        for row in rows
    ]


async def current(session: AsyncSession, user_id: uuid.UUID) -> list[InjuryPublic]:
    """The injuries not over yet."""
    return [i for i in await list_injuries(session, user_id) if i.ended_on is None]


async def get(session: AsyncSession, user_id: uuid.UUID, injury_id: uuid.UUID) -> Injury | None:
    injury = await session.get(Injury, injury_id)
    return injury if injury is not None and injury.user_id == user_id else None


async def detail(session: AsyncSession, injury: Injury) -> InjuryDetail:
    rows = await session.exec(
        select(InjuryCheckIn)
        .where(col(InjuryCheckIn.injury_id) == injury.id)
        .order_by(col(InjuryCheckIn.checked_on).desc(), col(InjuryCheckIn.created_at).desc())
    )
    check_ins = [CheckInPublic.model_validate(row) for row in rows]
    return InjuryDetail.model_validate(
        injury,
        update={"check_ins": check_ins, "last_check_in": check_ins[0] if check_ins else None},
    )


async def _injury_by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str | None
) -> Injury | None:
    if client_id is None:
        return None
    query = select(Injury).where(Injury.user_id == user_id, Injury.client_id == client_id)
    return (await session.exec(query)).first()


async def create(
    session: AsyncSession, user_id: uuid.UUID, new: InjuryCreate
) -> tuple[Injury, bool]:
    """Add an injury: the row, and whether it's new. With a `client_id` the user has stored
    already (a retry whose answer was lost), that injury is returned as it is, whatever the rest
    of the request says, and nothing is stored. Raises InjuryError."""
    if found := await _injury_by_client_id(session, user_id, new.client_id):
        return found, False
    name = blank_to_none(new.name)
    if name is None:
        raise InjuryError("Say what it is.")
    _check_dates(new.started_on, new.ended_on, await today(session, user_id))
    count = (await session.exec(select(func.count()).where(col(Injury.user_id) == user_id))).one()
    if count >= MAX_PER_USER:
        # A copy sent at the same moment may have been stored since the look above, and be
        # what's counted: a retry gets it back, never a refusal.
        if found := await _injury_by_client_id(session, user_id, new.client_id):
            return found, False
        raise InjuryError(f"You already have {MAX_PER_USER} injuries: delete an old one first.")
    values = {
        "id": uuid.uuid4(),
        "user_id": user_id,
        "name": name,
        "body_part": blank_to_none(new.body_part),
        "side": new.side.value if new.side else None,
        "started_on": new.started_on,
        "ended_on": new.ended_on,
        "note": blank_to_none(new.note),
        "client_id": new.client_id,
    }
    # Two copies of one request at once: the unique (user_id, client_id) lets one in, and the
    # other finds it.
    insert_row = (
        insert(Injury)
        .values(**values)
        .on_conflict_do_nothing(constraint="uq_injuries_client")
        .returning(col(Injury.id))
    )
    inserted = (await session.exec(insert_row)).first()
    await session.commit()
    if inserted is None:
        found = await _injury_by_client_id(session, user_id, new.client_id)
        assert found is not None  # only a client id can clash
        return found, False
    injury = await session.get(Injury, inserted[0])
    assert injury is not None
    return injury, True


async def update(session: AsyncSession, injury: Injury, changes: InjuryUpdate) -> Injury:
    """Change the fields given (`ended_on: None` makes it current again). It can't start after
    its first check-in. Raises InjuryError."""
    given = changes.model_dump(exclude_unset=True)
    if "name" in given:
        name = blank_to_none(given["name"])
        if name is None:
            raise InjuryError("Say what it is.")
        given["name"] = name
    for field in ("body_part", "note"):
        if field in given:
            given[field] = blank_to_none(given[field])
    if given.get("side") is not None:
        given["side"] = changes.side.value if changes.side else None
    if given.get("started_on", injury.started_on) is None:
        raise InjuryError("Say when it started.")
    started_on = given.get("started_on", injury.started_on)
    _check_dates(
        started_on, given.get("ended_on", injury.ended_on), await today(session, injury.user_id)
    )
    if started_on > injury.started_on:
        # Check-ins can't be before it started: moving the start past one would leave it out.
        first = (
            await session.exec(
                select(func.min(InjuryCheckIn.checked_on)).where(
                    col(InjuryCheckIn.injury_id) == injury.id
                )
            )
        ).one()
        if first is not None and started_on > first:
            raise InjuryError(
                f"It can't start after its first check-in ({first:%-d %b %Y}): delete that "
                "check-in first, or start it on or before then."
            )
    for field, value in given.items():
        setattr(injury, field, value)
    session.add(injury)
    await session.commit()
    await session.refresh(injury)
    return injury


async def delete(session: AsyncSession, injury: Injury) -> None:
    """Delete it and its check-ins."""
    await session.delete(injury)
    await session.commit()


async def _check_in_by_client_id(
    session: AsyncSession, injury: Injury, client_id: str | None
) -> InjuryCheckIn | None:
    if client_id is None:
        return None
    query = select(InjuryCheckIn).where(
        InjuryCheckIn.injury_id == injury.id, InjuryCheckIn.client_id == client_id
    )
    return (await session.exec(query)).first()


async def add_check_in(
    session: AsyncSession, injury: Injury, new: CheckInCreate
) -> tuple[InjuryCheckIn, bool]:
    """Add a check-in: the row, and whether it's new. With a `client_id` the injury has already
    (a retry), that check-in is returned as it is and nothing is stored. Raises InjuryError."""
    if found := await _check_in_by_client_id(session, injury, new.client_id):
        return found, False
    now = await today(session, injury.user_id)
    on = new.checked_on or now
    if on > now:
        raise InjuryError("A check-in can't be after today.")
    if on < injury.started_on:
        raise InjuryError("A check-in can't be before the injury started.")
    count = (
        await session.exec(select(func.count()).where(col(InjuryCheckIn.injury_id) == injury.id))
    ).one()
    if count >= MAX_CHECK_INS:
        if found := await _check_in_by_client_id(session, injury, new.client_id):
            return found, False  # a copy sent at the same moment, stored since the look above
        raise InjuryError(f"This injury already has {MAX_CHECK_INS} check-ins.")
    values = {
        "id": uuid.uuid4(),
        "injury_id": injury.id,
        "checked_on": on,
        "pain": new.pain,
        "feeling": new.feeling.value if new.feeling else None,
        "note": blank_to_none(new.note),
        "client_id": new.client_id,
    }
    insert_row = (
        insert(InjuryCheckIn)
        .values(**values)
        .on_conflict_do_nothing(constraint="uq_injury_check_ins_client")
        .returning(col(InjuryCheckIn.id))
    )
    inserted = (await session.exec(insert_row)).first()
    await session.commit()
    if inserted is None:
        found = await _check_in_by_client_id(session, injury, new.client_id)
        assert found is not None  # only a client id can clash
        return found, False
    check_in = await session.get(InjuryCheckIn, inserted[0])
    assert check_in is not None
    return check_in, True


async def delete_check_in(session: AsyncSession, injury: Injury, check_in_id: uuid.UUID) -> bool:
    check_in = await session.get(InjuryCheckIn, check_in_id)
    if check_in is None or check_in.injury_id != injury.id:
        return False
    await session.delete(check_in)
    await session.commit()
    return True


def activities_from(injury: Injury, last_check_in: date | None, today: date) -> tuple[date, date]:
    """The dates an injury's course shows activities for: from its start to its end (or
    `today`, the user's, while it lasts, or its last check-in if later), at most the last
    COURSE_DAYS of that."""
    last = injury.ended_on or today
    if last_check_in is not None:
        last = max(last, last_check_in)
    return max(injury.started_on, last - timedelta(days=COURSE_DAYS - 1)), last


def _window(
    injury: Injury,
    last_check_in: date | None,
    tz: tzinfo,
    sport_types: tuple[str, ...] = (),
    presets: tuple[str, ...] | None = None,
) -> ActivityFilters:
    """The activities an injury's course may show (see `activities_from`), narrowed to these
    sport types and presets (as on the Activities and Totals pages), with days in `tz` (the
    user's time zone)."""
    first, last = activities_from(injury, last_check_in, server_time.now().astimezone(tz).date())
    return ActivityFilters(
        sport_types=sport_types,
        presets=presets,
        after=datetime.combine(first, time(), tz),
        before=datetime.combine(last + timedelta(days=1), time(), tz),
    )


def last_check_in(details: InjuryDetail) -> date | None:
    """The date of its latest check-in, if it has any."""
    return details.check_ins[0].checked_on if details.check_ins else None


async def course(
    session: AsyncSession,
    injury: Injury,
    sport_types: tuple[str, ...] = (),
    presets: tuple[str, ...] | None = None,
    details: InjuryDetail | None = None,
) -> list[CourseDay]:
    """Each date with check-ins or activities, newest first. Every check-in is listed; the
    activities only for the dates `activities_from` gives (at most COURSE_DAYS), and only those
    of these sport types and presets if given. Dates are in the user's time zone (or the
    server's TIMEZONE). `details`: the injury's, if already loaded."""
    details = details or await detail(session, injury)
    tz = await zone(session, injury.user_id)
    window = _window(injury, last_check_in(details), tz, sport_types, presets)
    rows = await session.exec(
        select(StravaActivity)
        .where(*activities.conditions(injury.user_id, window))
        .order_by(col(StravaActivity.start_date), col(StravaActivity.id))
    )
    days: dict[date, CourseDay] = {}

    def day(on: date) -> CourseDay:
        return days.setdefault(on, CourseDay(date=on, check_ins=[], activities=[]))

    for check_in in reversed(details.check_ins):  # oldest first within a day
        day(check_in.checked_on).check_ins.append(check_in)
    for activity in rows:
        if activity.start_date is not None:
            day(activity.start_date.astimezone(tz).date()).activities.append(
                CourseActivity(
                    id=activity.id,
                    name=activity.local_name or activity.name,
                    sport_type=activity.sport_type,
                    start_date=activity.start_date,
                    attribution=garmin_attribution(activity.device_name),
                )
            )
    return [days[on] for on in sorted(days, reverse=True)]


async def course_sports(
    session: AsyncSession, injury: Injury, details: InjuryDetail | None = None
) -> dict[str, int]:
    """How many activities of each sport type its course could show, for its sport filter.
    `details`: the injury's, if already loaded."""
    details = details or await detail(session, injury)
    window = _window(injury, last_check_in(details), await zone(session, injury.user_id))
    return (await activities.count_activities(session, injury.user_id, window)).by_sport_type
