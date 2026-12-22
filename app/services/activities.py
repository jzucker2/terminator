"""Read stored activities from Postgres. Never calls Strava; only returns what's been synced."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any

from sqlalchemy import ColumnElement, and_, literal, literal_column, or_
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.time import with_server_tz
from app.core.version import get_version
from app.models import StravaAccount, StravaActivity, StravaGear
from app.models.strava import (
    GARMIN,
    GENERIC_NAME_PATTERN,
    ActivityCount,
    ActivityDetail,
    ActivityPage,
    ActivityPublic,
    ActivitySums,
    ActivityTotals,
    ActivityTotalsBucket,
    Period,
    garmin_attribution,
)
from app.models.user import User, WeekStart
from app.services import conditions as conditions_service
from app.services import names, paging, push
from app.services import presets as preset_service
from app.services import strava as strava_service
from app.services.strava import SPORT_TYPES, ActivityChanges

# Key for activities with no sport type in ActivityCount.by_sport_type.
UNKNOWN_SPORT = "unknown"
# gear_id filter value for activities with no gear.
NO_GEAR = "none"


@dataclass(frozen=True)
class ActivityFilters:
    # Any of these sport types (exact match). "unknown" matches activities with none.
    # Empty means all.
    sport_types: tuple[str, ...] = ()
    # Any of these Strava gear ids. "none" matches activities without gear. Empty means all.
    gear_ids: tuple[str, ...] = ()
    # Bounds on start_date: `after` is inclusive, `before` exclusive. Naive values use TIMEZONE.
    after: datetime | None = None
    before: datetime | None = None
    # Strava's flags. None means either.
    commute: bool | None = None
    trainer: bool | None = None
    manual: bool | None = None
    private: bool | None = None
    # True: only activities still named as Strava names new ones ("Morning Run"), so not
    # renamed yet. False: only renamed ones. None means either.
    generic_name: bool | None = None
    # Any of these name presets: activities renamed with one, or named like one (see
    # workout_key). None means all; empty means none (a user without presets).
    presets: tuple[str, ...] | None = None
    # Any of these gaps (`push.Missing`: shoes, name, preset, stretch), by the rules of each
    # activity's `missing` (`push.gaps`; see missing_clause). Empty means all.
    missing: tuple[push.Missing, ...] = ()
    # The user's name presets (`presets.ordered`), which `missing` needs for `preset`: a
    # workout named like one has its preset.
    known_presets: tuple[str, ...] = ()
    # The user's post-run stretch window (`stretch_window_h`), or None with the stretch off
    # (`push.stretch_window`), which `missing` needs for `stretch`.
    stretch_window_h: int | None = None
    # True: only activities with their full details stored (laps, splits, best efforts, ...).
    # False: only those without, or with ones from an older DETAILS_VERSION, which backfills
    # and the trickle would fetch again (`strava.needs_details`). None means either.
    details: bool | None = None


def workout_key() -> ColumnElement[str]:
    """The preset an activity counts as, as `presets.key` spells it: the preset it was renamed
    with (preset_name), or else its name (a local rename first). The rotation's rule
    (`rotation._workout_key`), in SQL: keep the two in step."""
    name = func.coalesce(
        func.nullif(col(StravaActivity.preset_name), ""),
        func.nullif(col(StravaActivity.local_name), ""),
        func.nullif(col(StravaActivity.name), ""),
        "",
    )
    # Python's str.split() trims and splits on any whitespace; \s+ and btrim do the same.
    return func.lower(func.btrim(func.regexp_replace(name, r"\s+", " ", "g")))


def _shown_name() -> ColumnElement[str]:
    """The name an activity shows (a local rename first), as `push.gaps` reads it."""
    return func.coalesce(
        func.nullif(col(StravaActivity.local_name), ""), col(StravaActivity.name), ""
    )


def missing_clause(
    user_id: uuid.UUID,
    gaps: Sequence[push.Missing],
    known_presets: Sequence[str],
    stretch_window_h: int | None = None,
) -> ColumnElement[bool]:
    """Activities missing any of `gaps`, by `push.gaps`' rules in SQL (keep the two in step;
    tests/test_activity_missing.py checks they agree):

    - shoes: a run with no gear, or the user's default gear (`push.default_gear`);
    - name: a run or yoga still named as Strava names new ones;
    - preset: a workout not renamed with a preset (`preset_name`) nor named like one of
      `known_presets` (case and spacing don't count, as `presets.key`), the name tidied first
      as `presets.find` does (`names.sql_tidy`);
    - stretch: a run with no post-run stretch after it within `stretch_window_h` hours of its
      end (`push.stretched`); never, with the stretch off (None).
    """
    sport = col(StravaActivity.sport_type)
    generic = _shown_name().regexp_match(GENERIC_NAME_PATTERN)
    found: list[ColumnElement[bool]] = []
    if push.Missing.shoes in gaps:
        gear = col(StravaActivity.gear_id)
        found.append(
            sport.in_(push.RUN_SPORTS)
            & (gear.is_(None) | gear.in_(push.default_gear(user_id).scalar_subquery()))
        )
    if push.Missing.name in gaps:
        found.append(sport.in_(push.RUN_SPORTS | push.YOGA_SPORTS) & generic)
    if push.Missing.preset in gaps:
        key = func.lower(names.sql_tidy(_shown_name()))
        keys = {preset_service.key(p) for p in known_presets} - {""}
        named = key.in_(keys) if keys else literal(False)
        found.append(
            sport.in_(push.WORKOUT_SPORTS) & col(StravaActivity.preset_name).is_(None) & ~named
        )
    if push.Missing.stretch in gaps:
        found.append(
            sport.in_(push.RUN_SPORTS) & ~push.stretched(stretch_window_h)
            if stretch_window_h is not None
            else literal(False)
        )
    return or_(*found) if found else literal(True)


def conditions(user_id: uuid.UUID, f: ActivityFilters) -> list[ColumnElement[bool]]:
    """WHERE conditions for the user's activities that match `f`, for other services' queries
    (an injury's course), so filters mean the same everywhere."""
    return _conditions(user_id, f)


def _conditions(user_id: uuid.UUID, f: ActivityFilters) -> list[ColumnElement[bool]]:
    conds: list[ColumnElement[bool]] = [col(StravaActivity.user_id) == user_id]
    if f.sport_types:
        named = [s for s in f.sport_types if s != UNKNOWN_SPORT]
        matches: list[ColumnElement[bool]] = []
        if named:
            matches.append(col(StravaActivity.sport_type).in_(named))
        if UNKNOWN_SPORT in f.sport_types:
            # The same rows count_activities groups under "unknown": no sport type at all.
            matches.append(col(StravaActivity.sport_type).is_(None))
            matches.append(col(StravaActivity.sport_type) == "")
        conds.append(or_(*matches))
    if f.gear_ids:
        gear = [g for g in f.gear_ids if g != NO_GEAR]
        gear_matches: list[ColumnElement[bool]] = []
        if gear:
            gear_matches.append(col(StravaActivity.gear_id).in_(gear))
        if NO_GEAR in f.gear_ids:
            gear_matches.append(col(StravaActivity.gear_id).is_(None))
        conds.append(or_(*gear_matches))
    if after := with_server_tz(f.after):
        conds.append(col(StravaActivity.start_date) >= after)
    if before := with_server_tz(f.before):
        conds.append(col(StravaActivity.start_date) < before)
    for column, wanted in (
        (StravaActivity.commute, f.commute),
        (StravaActivity.trainer, f.trainer),
        (StravaActivity.manual, f.manual),
        (StravaActivity.private, f.private),
    ):
        if wanted is not None:
            conds.append(col(column).is_(wanted))
    if f.generic_name is not None:
        shown = func.coalesce(col(StravaActivity.local_name), col(StravaActivity.name), "")
        generic = shown.regexp_match(GENERIC_NAME_PATTERN)
        conds.append(generic if f.generic_name else ~generic)
    if f.presets is not None:
        # A blank name is never a preset (untitled activities have the key "").
        keys = {preset_service.key(p) for p in f.presets} - {""}
        conds.append(workout_key().in_(keys) if keys else literal(False))
    if f.missing:
        conds.append(missing_clause(user_id, f.missing, f.known_presets, f.stretch_window_h))
    if f.details is not None:
        needs = strava_service.needs_details_clause()
        conds.append(~needs if f.details else needs)
    return conds


async def list_activities(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int,
    offset: int,
    filters: ActivityFilters | None = None,
    cursor: str | None = None,
) -> ActivityPage:
    """A page of the user's activities, newest first: from `offset`, or right after `cursor`
    (a page's `next_cursor`; raises paging.CursorError for one it didn't give). `total` counts
    everything matching `filters`, cursor or not."""
    query = select(StravaActivity).where(*_conditions(user_id, filters or ActivityFilters()))
    total = (await session.exec(select(func.count()).select_from(query.subquery()))).one()
    if cursor is not None:
        query = query.where(_after_cursor(paging.decode(cursor)))
    found = list(
        await session.exec(
            # id breaks ties so paging is stable; NULL dates go last, not first.
            query.order_by(
                col(StravaActivity.start_date).desc().nulls_last(), col(StravaActivity.id)
            )
            .limit(limit + 1)  # one more, to know whether there's a next page
            .offset(offset)
        )
    )
    rows, more = found[:limit], len(found) > limit
    return ActivityPage(
        items=[ActivityPublic.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
        next_cursor=paging.encode(rows[-1].start_date, rows[-1].id) if more else None,
    )


def _after_cursor(at: paging.Cursor) -> ColumnElement[bool]:
    """Activities after `at` in the list's order (start time newest first, those without one
    last, then id)."""
    start, row_id = col(StravaActivity.start_date), col(StravaActivity.id)
    if at.when is None:  # among those without a start time, at the end
        return and_(start.is_(None), row_id > at.id)
    return or_(start < at.when, and_(start == at.when, row_id > at.id), start.is_(None))


async def fill_missing(session: AsyncSession, user: User, items: Sequence[ActivityPublic]) -> None:
    """Set each activity's `missing` (`push.gaps`), with one query for the user's default gear
    and one for which runs have no post-run stretch, and its `conditions_summary` (one query
    per conditions table)."""
    if not items:
        return
    await conditions_service.fill_summaries(session, items)
    defaults = set((await session.exec(push.default_gear(user.id))).all())
    query = push.unstretched(
        user, [i.id for i in items if push.sport_for(i.sport_type) is push.Sport.run]
    )
    no_stretch = set((await session.exec(query)).all()) if query is not None else set()
    for item in items:
        found = push.gaps(user, item, defaults, no_stretch=item.id in no_stretch)
        item.missing = [str(gap) for gap in found]


async def with_missing(session: AsyncSession, user: User, page: ActivityPage) -> ActivityPage:
    """A page from `list_activities`, with each activity's `missing` (for the API)."""
    await fill_missing(session, user, page.items)
    return page


async def detail(session: AsyncSession, user: User, activity: StravaActivity) -> ActivityDetail:
    """One activity as the API returns it, with its `missing`."""
    shown = ActivityDetail.model_validate(activity)
    await fill_missing(session, user, [shown])
    return shown


# --- Dry runs (a sample notification's buttons, #66) ----------------------------------------


async def edit_refusal(session: AsyncSession, user_id: uuid.UUID) -> str | None:
    """Why an edit on Strava would be refused before Strava is asked (`strava.EditError`'s
    code, as `strava._write` checks it), or None: for dry runs, which never call Strava."""
    account = (
        await session.exec(select(StravaAccount).where(col(StravaAccount.user_id) == user_id))
    ).first()
    if account is None:
        return "not_linked"
    if not strava_service.can_write(account):
        return "edit_scope"
    return None


async def preview(
    session: AsyncSession, user: User, activity: StravaActivity, changes: dict[str, Any]
) -> ActivityDetail:
    """The activity as the API would return it with `changes` (its fields) applied, and its
    `missing` worked out again, without changing anything: for dry runs."""
    shown = ActivityDetail.model_validate(activity).model_copy(update=changes)
    await fill_missing(session, user, [shown])
    return shown


def renamed(
    activity: StravaActivity, name: str, *, preset: bool, on_strava: bool
) -> dict[str, Any]:
    """The fields a rename would change (`strava.rename_activity`, or `rename_locally`). On
    Strava, the description gets our note, added to the stored description (Strava's own may be
    newer: a dry run doesn't ask)."""
    link = name if preset else None
    if not on_strava:
        return {"local_name": None if name == activity.name else name, "preset_name": link}
    note = strava_service.with_note(activity.description, get_version())
    return {"name": name, "local_name": None, "preset_name": link, "description": note}


def edited(activity: StravaActivity, changes: ActivityChanges) -> dict[str, Any]:
    """The fields an edit would change (`strava.edit_activity`), with our note on the
    description, as above."""
    out: dict[str, Any] = {}
    if changes.sport_type is not None:
        out["sport_type"] = changes.sport_type
    if changes.gear_id is not None:
        out["gear_id"] = None if changes.gear_id == strava_service.NO_GEAR else changes.gear_id
    for flag in ("commute", "trainer"):
        value = getattr(changes, flag)
        if value is not None:
            out[flag] = value
    text = activity.description if changes.description is None else changes.description
    out["description"] = strava_service.with_note(text, get_version())
    return out


async def count_missing_details(session: AsyncSession, user_id: uuid.UUID | None) -> int:
    """How many of the user's activities (everyone's, with None) have no full details yet, or
    outdated ones, as a backfill sees it."""
    query = strava_service.missing_details_query(user_id).subquery()
    return (await session.exec(select(func.count()).select_from(query))).one()


async def activity_counts(session: AsyncSession) -> dict[str, int]:
    """For the activities gauges: every stored activity, how many of them backfills and the
    trickle would still fetch full details for (two counts over strava_activities, so they grow
    with it; see docs/metrics.md), and how many wait for a deletion check (`unlisted_at`)."""
    stored = (await session.exec(select(func.count()).select_from(StravaActivity))).one()
    # Uses a partial index (ix_strava_activities_unlisted), so it's cheap at any table size.
    # 0 while STRAVA_FORGET_UNLISTED is off: no check runs, so marks left from when it was on
    # aren't waiting for anything (turned on again, the next check asks about them).
    unlisted = 0
    if get_settings().strava_forget_unlisted:
        unlisted = (
            await session.exec(
                select(func.count())
                .select_from(StravaActivity)
                .where(col(StravaActivity.unlisted_at).is_not(None))
            )
        ).one()
    return {
        "stored": stored,
        "missing_details": await count_missing_details(session, None),
        "unlisted": unlisted,
    }


async def count_activities(
    session: AsyncSession, user_id: uuid.UUID, filters: ActivityFilters | None = None
) -> ActivityCount:
    """How many of the user's activities match, in total and per sport type."""
    rows = await session.exec(
        select(StravaActivity.sport_type, func.count())
        .where(*_conditions(user_id, filters or ActivityFilters()))
        .group_by(col(StravaActivity.sport_type))
    )
    by_sport: dict[str, int] = {}
    for sport, n in rows:
        key = sport or UNKNOWN_SPORT
        by_sport[key] = by_sport.get(key, 0) + n
    # Largest first, then by name, so the order is stable.
    ordered = dict(sorted(by_sport.items(), key=lambda kv: (-kv[1], kv[0])))
    return ActivityCount(count=sum(ordered.values()), by_sport_type=ordered)


async def activity_totals(
    session: AsyncSession,
    user_id: uuid.UUID,
    period: Period,
    *,
    by_sport: bool = False,
    by_preset: Sequence[str] | None = None,
    filters: ActivityFilters | None = None,
    week_start: WeekStart = WeekStart.monday,
    tz: tzinfo | None = None,
) -> ActivityTotals:
    """Sums per week, month or year (optionally per sport, or per preset), bucketed in `tz`
    (the user's time zone; the server's TIMEZONE without one). Weeks start on `week_start`.

    `by_preset` (the user's presets, in order) gives one bucket per period and preset, named
    as spelled there; activities that aren't one of them are left out.
    Activities without a start time can't be placed in a period, so they're left out.
    """
    if by_sport and by_preset is not None:
        raise ValueError("by_sport and by_preset can't be combined")
    spelling: dict[str, str] = {}
    for name in by_preset or ():
        if preset_service.key(name):  # never a blank one: untitled activities would match
            spelling.setdefault(preset_service.key(name), name)
    conditions = _conditions(user_id, filters or ActivityFilters())
    if by_preset is not None:
        # No presets at all: nothing counts as one.
        conditions.append(workout_key().in_(spelling) if spelling else literal(False))
    zone_name = str(tz or get_settings().timezone)
    local = func.timezone(zone_name, col(StravaActivity.start_date))
    # Postgres weeks start on Monday. For another first day, shift every time forward so that
    # day lands on a Monday, truncate, and shift the bucket back.
    week_start = WeekStart(week_start)  # the column loads as a plain string
    shift = (7 - week_start.weekday) % 7
    if period is Period.week and shift:
        # `shift` is 1..6, never user input, so a literal is safe here.
        offset: ColumnElement[Any] = literal_column(f"interval '{shift} days'")
        bucket = func.date_trunc(period.value, local + offset) - offset
    else:
        bucket = func.date_trunc(period.value, local)
    # Compute the bucket once in a subquery, then group the outer query by its column.
    # (Grouping by the expression itself would repeat its bound parameters, which
    # Postgres treats as a different expression from the one in SELECT.)
    # sqlmodel's select() takes any number of columns at runtime, but its type hints stop
    # at four, hence the ignores below.
    rows = (
        select(  # type: ignore[call-overload]
            bucket.label("start"),
            func.coalesce(col(StravaActivity.sport_type), "").label("sport"),
            workout_key().label("workout"),
            col(StravaActivity.distance_m).label("distance_m"),
            col(StravaActivity.moving_time_s).label("moving_time_s"),
            col(StravaActivity.elapsed_time_s).label("elapsed_time_s"),
            col(StravaActivity.total_elevation_gain_m).label("gain_m"),
        )
        .where(
            *conditions,
            col(StravaActivity.start_date).is_not(None),
        )
        .subquery()
    )
    if by_sport:
        keys = [rows.c.start, rows.c.sport]
    elif by_preset is not None:
        keys = [rows.c.start, rows.c.workout]
    else:
        keys = [rows.c.start]
    result = await session.exec(
        select(  # type: ignore[call-overload]
            *keys,
            func.count(),
            func.coalesce(func.sum(rows.c.distance_m), 0.0),
            func.coalesce(func.sum(rows.c.moving_time_s), 0),
            func.coalesce(func.sum(rows.c.elapsed_time_s), 0),
            func.coalesce(func.sum(rows.c.gain_m), 0.0),
        )
        .group_by(*keys)
        .order_by(*keys)
    )

    buckets: list[ActivityTotalsBucket] = []
    for row in result:
        start, *group, n, dist, moving, elapsed, gain = row
        buckets.append(
            ActivityTotalsBucket(
                start=start.date(),
                sport_type=(group[0] or UNKNOWN_SPORT) if by_sport else None,
                preset=spelling[group[0]] if by_preset is not None else None,
                count=n,
                distance_m=float(dist),
                moving_time_s=int(moving),
                elapsed_time_s=int(elapsed),
                total_elevation_gain_m=float(gain),
            )
        )
    # By period, then sport label (so "unknown" sorts with the names, not first), or then
    # presets in the order given.
    order = {name: n for n, name in enumerate(spelling.values())}
    buckets.sort(key=lambda b: (b.start, b.sport_type or "", order.get(b.preset or "", 0)))
    total = ActivitySums(
        count=sum(b.count for b in buckets),
        distance_m=sum(b.distance_m for b in buckets),
        moving_time_s=sum(b.moving_time_s for b in buckets),
        elapsed_time_s=sum(b.elapsed_time_s for b in buckets),
        total_elevation_gain_m=sum(b.total_elevation_gain_m for b in buckets),
    )
    return ActivityTotals(
        period=period,
        timezone=zone_name,
        week_start=week_start,
        by_sport=by_sport,
        by_preset=by_preset is not None,
        buckets=buckets,
        total=total,
        garmin_devices=await garmin_devices(
            session, user_id, [*conditions, col(StravaActivity.start_date).is_not(None)]
        ),
    )


async def garmin_devices(
    session: AsyncSession, user_id: uuid.UUID, where: Sequence[ColumnElement[bool]]
) -> list[str]:
    """The Garmin devices that recorded any of the user's activities matching `where` (such
    as `conditions` gives), named as Garmin asks beside totals built from its devices' data
    ("Garmin Forerunner 265"); sorted."""
    names = await session.exec(
        select(col(StravaActivity.device_name))
        .where(
            col(StravaActivity.user_id) == user_id,
            *where,
            col(StravaActivity.device_name).ilike(f"{GARMIN}%"),
        )
        .distinct()
    )
    return sorted({a for name in names if (a := garmin_attribution(name)) is not None})


async def get_activity(
    session: AsyncSession, user_id: uuid.UUID, activity_id: uuid.UUID
) -> StravaActivity | None:
    activity = await session.get(StravaActivity, activity_id)
    if activity is None or activity.user_id != user_id:
        return None
    return activity


async def rename_locally(
    session: AsyncSession, activity: StravaActivity, name: str, preset: bool = False
) -> None:
    """Show `name` here without changing Strava. Giving Strava's own name back clears it.
    `preset`: `name` is a name preset, so link the activity to it (or clear the link)."""
    activity.local_name = None if name == activity.name else name
    activity.preset_name = name if preset else None
    session.add(activity)
    await session.commit()


GEAR_REMOVAL_OFF = "Removing gear is turned off. Allow it in Settings, under Strava edits, first."


async def check_changes(session: AsyncSession, user: User, changes: ActivityChanges) -> str | None:
    """Why `changes` can't be sent to Strava (a message to show), or None if they can.
    Shared by the API and the GUI. GEAR_REMOVAL_OFF when they'd remove gear and the user
    hasn't allowed that."""
    user_id = user.id
    if changes == ActivityChanges():
        return "Nothing to change."
    if changes.gear_id == strava_service.NO_GEAR and not user.allow_gear_removal:
        return GEAR_REMOVAL_OFF
    if "\0" in (changes.description or ""):  # Strava would be changed before we failed to store it
        return "A description can't contain a NUL character."
    if changes.sport_type is not None and changes.sport_type not in SPORT_TYPES:
        return "That isn't one of Strava's sport types."
    if changes.gear_id not in (None, strava_service.NO_GEAR):
        gear = (
            await session.exec(
                select(StravaGear.id).where(
                    StravaGear.user_id == user_id, StravaGear.strava_id == changes.gear_id
                )
            )
        ).first()
        if gear is None:
            return "That isn't one of your shoes or bikes."
    return None


async def sums_by_sport(
    session: AsyncSession, user_id: uuid.UUID, filters: ActivityFilters
) -> list[ActivityTotalsBucket]:
    """Sums per sport type over everything matching `filters` (no periods), most activities
    first. Each bucket's `start` is the earliest activity's day; activities without a start
    time are left out, as in activity_totals."""
    rows = await session.exec(
        select(  # type: ignore[call-overload]
            col(StravaActivity.sport_type),
            func.min(col(StravaActivity.start_date)),
            func.count(),
            func.coalesce(func.sum(StravaActivity.distance_m), 0.0),
            func.coalesce(func.sum(StravaActivity.moving_time_s), 0),
            func.coalesce(func.sum(StravaActivity.elapsed_time_s), 0),
            func.coalesce(func.sum(StravaActivity.total_elevation_gain_m), 0.0),
        )
        .where(*_conditions(user_id, filters), col(StravaActivity.start_date).is_not(None))
        .group_by(col(StravaActivity.sport_type))
    )
    # NULL and "" are both "unknown", so merge them here rather than in SQL.
    merged: dict[str, ActivityTotalsBucket] = {}
    for sport, first, n, dist, moving, elapsed, gain in rows:
        key = sport or UNKNOWN_SPORT
        bucket = merged.get(key)
        if bucket is None:
            merged[key] = ActivityTotalsBucket(
                start=first.date(),
                sport_type=key,
                count=n,
                distance_m=float(dist),
                moving_time_s=int(moving),
                elapsed_time_s=int(elapsed),
                total_elevation_gain_m=float(gain),
            )
        else:
            bucket.start = min(bucket.start, first.date())
            bucket.count += n
            bucket.distance_m += float(dist)
            bucket.moving_time_s += int(moving)
            bucket.elapsed_time_s += int(elapsed)
            bucket.total_elevation_gain_m += float(gain)
    return sorted(merged.values(), key=lambda b: (-b.count, -b.moving_time_s, b.sport_type or ""))
