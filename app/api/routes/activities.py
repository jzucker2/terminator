"""Activities stored in Postgres. Only the edits (rename, PATCH) call Strava."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, QueueDep, SessionDep
from app.core import time as server_time
from app.models.conditions import ActivityConditions, LookupProgress
from app.models.job import DetailsBackfill, LookupQueued
from app.models.strava import (
    ActivityCount,
    ActivityDetail,
    ActivityEdit,
    ActivityPage,
    ActivityRecords,
    ActivityRename,
    ActivityTotals,
    JobAccepted,
    Period,
)
from app.models.user import WeekStart
from app.services import activities, breakdowns, conditions, names, paging, presets, push, strava
from app.services.activities import ActivityFilters
from app.worker import followups
from app.worker.queue import enqueue_once

router = APIRouter(prefix="/activities", tags=["activities"])


def activity_filters(
    user: CurrentUser,
    sport_type: Annotated[
        list[str] | None,
        Query(
            description="Repeat for several, e.g. sport_type=Run&sport_type=TrailRun. "
            '"unknown" matches activities with no sport type.'
        ),
    ] = None,
    gear_id: Annotated[
        list[str] | None,
        Query(
            description='Strava gear id, e.g. g28416614. Repeat for several. "none" matches '
            "activities with no gear."
        ),
    ] = None,
    after: Annotated[
        datetime | None,
        Query(
            description="Start time at or after this (ISO 8601; without an offset, in your "
            "time zone, or the server's TIMEZONE if you haven't set one)"
        ),
    ] = None,
    before: Annotated[
        datetime | None,
        Query(description="Start time before this (ISO 8601; without an offset, as `after`)"),
    ] = None,
    commute: bool | None = None,
    trainer: Annotated[bool | None, Query(description="Indoor / trainer activities")] = None,
    manual: Annotated[bool | None, Query(description="Entered by hand, not recorded")] = None,
    private: bool | None = None,
    generic_name: Annotated[
        bool | None,
        Query(
            description='true: only activities still named as Strava names new ones ("Morning '
            'Run", "Lunch Activity"), so not renamed yet. false: only renamed ones.'
        ),
    ] = None,
    preset: Annotated[
        list[str] | None,
        Query(
            description="Name preset, e.g. Leg Day. Repeat for several. Matches activities "
            "renamed with it or named like it (case and spacing don't count)."
        ),
    ] = None,
    missing: Annotated[
        list[push.Missing] | None,
        Query(
            description="What it's missing (`shoes`, `name`, `preset`, `stretch`), as each "
            "activity's `missing` says: repeat for any of several, e.g. "
            "missing=shoes&missing=name."
        ),
    ] = None,
    details: Annotated[
        bool | None,
        Query(
            description="true: only activities with their full details stored (laps, splits, "
            "best efforts, ...). false: only those without, or with outdated ones, which "
            "backfills fetch again."
        ),
    ] = None,
) -> ActivityFilters:
    """Query filters shared by the list, count, totals and records endpoints."""
    tz = server_time.zone(user.time_zone)
    return ActivityFilters(
        sport_types=tuple(sport_type or ()),
        gear_ids=tuple(gear_id or ()),
        after=server_time.with_server_tz(after, tz),
        before=server_time.with_server_tz(before, tz),
        commute=commute,
        trainer=trainer,
        manual=manual,
        private=private,
        generic_name=generic_name,
        presets=_presets(preset),
        missing=tuple(missing or ()),
        known_presets=tuple(presets.ordered(user)) if missing else (),
        stretch_window_h=push.stretch_window(user),
        details=details,
    )


def _presets(preset: list[str] | None) -> tuple[str, ...] | None:
    """The preset filter. Blank values (?preset=) are dropped: none left means no filter."""
    named = tuple(p for p in preset or () if p.strip())
    return named or None


FiltersDep = Annotated[ActivityFilters, Depends(activity_filters)]


async def paged(
    session: SessionDep,
    user_id: uuid.UUID,
    limit: int,
    offset: int,
    cursor: str | None,
    filters: ActivityFilters,
) -> ActivityPage:
    """activities.list_activities for the API: a bad cursor, or one with an offset, is a 422."""
    if cursor is not None and offset:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Send cursor or offset, not both"
        )
    try:
        return await activities.list_activities(
            session, user_id, limit=limit, offset=offset, filters=filters, cursor=cursor
        )
    except paging.CursorError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Not a cursor this server gave"
        ) from None


@router.get("")
async def list_activities(
    session: SessionDep,
    user: CurrentUser,
    filters: FiltersDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: Annotated[str | None, Query(max_length=500, description=paging.CURSOR_HELP)] = None,
) -> ActivityPage:
    """Your synced activities, newest first. Reads the local database only. Each says what it's
    missing (`missing`), as a new activity's notification would.

    Page with `next_cursor` (send it as `cursor`, with the same filters) rather than `offset`,
    so activities added or deleted while you page don't repeat or skip one."""
    page = await paged(session, user.id, limit, offset, cursor, filters)
    return await activities.with_missing(session, user, page)


# /count and /totals are declared before /{activity_id}, which would otherwise try to parse
# them as ids.
@router.get("/count")
async def count_activities(
    session: SessionDep, user: CurrentUser, filters: FiltersDep
) -> ActivityCount:
    """How many synced activities match the filters, in total and per sport type."""
    return await activities.count_activities(session, user.id, filters)


@router.get("/totals")
async def activity_totals(
    session: SessionDep,
    user: CurrentUser,
    filters: FiltersDep,
    period: Period = Period.month,
    by_sport: Annotated[bool, Query(description="One bucket per period and sport")] = False,
    by_preset: Annotated[
        bool,
        Query(
            description="One bucket per period and name preset (yours, see /users/me/"
            "name-presets). Activities that aren't a preset are left out. Not with by_sport."
        ),
    ] = False,
    week_start: Annotated[
        WeekStart | None, Query(description="First day of a week; default: your preference")
    ] = None,
) -> ActivityTotals:
    """Count, distance, time and elevation per week, month or year, oldest first.

    Periods follow your time zone (`time_zone` in PATCH /users/me/preferences), or the
    server's TIMEZONE if you haven't set one. Weeks start on your preference (Monday unless you
    chose Sunday in the GUI's settings), or on `week_start`. Empty periods are left out.
    An activity counts as a preset when it was renamed with it, or is named like it.
    """
    if by_sport and by_preset:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose by_sport or by_preset, not both"
        )
    return await activities.activity_totals(
        session,
        user.id,
        period,
        by_sport=by_sport,
        by_preset=presets.ordered(user) if by_preset else None,
        filters=filters,
        week_start=week_start or user.week_start,
        tz=server_time.zone(user.time_zone),
    )


@router.get("/records")
async def activity_records(
    session: SessionDep,
    user: CurrentUser,
    filters: FiltersDep,
    top: Annotated[
        int,
        Query(ge=1, le=breakdowns.TOP_MAX, description="How many efforts per distance"),
    ] = breakdowns.TOP_DEFAULT,
) -> ActivityRecords:
    """Your fastest best efforts per distance (Strava's 400m, 1K, mile, 5K, ...: the fastest
    stretch of each inside a run), among the activities that match the filters (`after` and
    `before` for a year, say), fastest first; a tie goes to the earlier run.

    Best efforts come with an activity's full details: `runs_without_details` counts the runs
    among the filtered ones without them, or with outdated ones, whose best efforts may be
    missing or out of date (`details=false` lists them). `years` are the years with best
    efforts, newest first, in your time zone (all of them, whatever the filters), to offer as
    periods.
    """
    return await breakdowns.records(
        session, user.id, server_time.zone(user.time_zone), filters, top
    )


@router.post("/conditions/lookup-missing", status_code=status.HTTP_202_ACCEPTED)
async def lookup_missing_conditions(user: CurrentUser, queue: QueueDep) -> LookupQueued:
    """Queue weather and air quality lookups for your recent outdoor activities that don't
    have them yet (e.g. you turned a source on after they synced, or a lookup failed). Uses
    what's stored, never Strava. Only the sources you turned on (and the server has on), only
    activities within FOLLOWUP_MAX_AGE_DAYS (for AirNow's air quality, AIRNOW_HISTORY_DAYS while
    the server has AIRNOW_HISTORY on, at most AIRNOW_HISTORY_PER_HOUR older ones an hour for
    everyone; for Open-Meteo, the same with OPEN_METEO_HISTORY and its own settings and budget;
    the rest wait for a later request). Each source is looked up on its own, so one that's
    stored doesn't stop another being looked up. One at a time: while one is pending this
    returns it with `already_queued: true`."""
    queued = await run_in_threadpool(
        enqueue_once,
        queue,
        followups.missing_key(user.id),
        followups.lookup_missing,
        str(user.id),
        user_id=user.id,
    )
    return LookupQueued(
        job_id=queued.job_id, status=queued.status, already_queued=not queued.created
    )


@router.get("/conditions/lookup-missing")
async def lookup_missing_progress(
    user: CurrentUser, session: SessionDep, queue: QueueDep
) -> LookupProgress:
    """Where the lookups your last "Look up missing" queued have got to: how many are waiting
    (for their source's turn, or a retry), running, finished or failed, and how many found a
    reading, by kind, with those still pending from the press before. `done` once nothing
    is left to wait for. 404 if you haven't pressed it (or not since jobs' results were kept,
    JOB_RESULT_TTL_S). Reads Redis and what's stored: poll it, every few seconds at most."""
    pressed = await run_in_threadpool(followups.press, queue, user.id)
    if pressed is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No lookups asked for")
    lookups = [(p.kind, p.activity_id, p.status) for p in pressed.lookups]
    return await conditions.progress(session, pressed.at, lookups, pressed.queueing)


@router.post("/details/backfill", status_code=status.HTTP_202_ACCEPTED)
async def backfill_details(
    body: DetailsBackfill, user: CurrentUser, queue: QueueDep
) -> LookupQueued:
    """Get full details for your newest `count` activities (at most 100) that don't have them
    (none fetched yet, or from an older details version). Chooses from what's stored, never
    Strava, then queues one details job each (one Strava call each), started 20 seconds apart
    across all users so syncs keep most of Strava's rate limit: 100 take about 35 minutes.
    Ones with a details job pending already are passed over, so asking again takes the next
    ones. One at a time: while one is pending this returns it with `already_queued: true`."""
    queued = await run_in_threadpool(
        enqueue_once,
        queue,
        followups.backfill_key(user.id),
        followups.backfill_details,
        str(user.id),
        body.count,
        user_id=user.id,
    )
    return LookupQueued(
        job_id=queued.job_id, status=queued.status, already_queued=not queued.created
    )


@router.get("/{activity_id}")
async def get_activity(
    activity_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> ActivityDetail:
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    return await activities.detail(session, user, activity)


@router.get("/{activity_id}/conditions")
async def get_conditions(
    activity_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> ActivityConditions:
    """Weather and air quality at the activity's start, from each source: the National
    Weather Service and AirNow (observations), and Open-Meteo (models, worldwide), each in
    `weather_sources` and `air_quality_sources` (observations first), and as before, NWS's as
    `weather` and AirNow's as `air_quality` (null without one, even with Open-Meteo's).
    Looked up after it was first synced if you turned that on (`look_up_weather`,
    `look_up_air_quality`, and `look_up_open_meteo` for Open-Meteo's, in
    PATCH /users/me/preferences), the server had that source on, and it was a recent outdoor
    activity (or an older one, with "Look up missing" and a *_HISTORY setting). SI units."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    return ActivityConditions.of(*await conditions.for_activity(session, activity_id))


@router.post("/{activity_id}/fetch-details")
async def fetch_details(
    activity_id: uuid.UUID, session: SessionDep, user: CurrentUser, queue: QueueDep
) -> ActivityDetail:
    """Get an activity's full details from Strava and store them. Syncs store summaries,
    which lack `calories_kcal`, `average_temp_c` and `perceived_exertion`, and in `raw` the
    description, private note, laps, splits, best efforts, segment efforts and photos. This
    fills them in and sets `details_fetched_at`; later syncs keep them. Needs no write
    permission. One Strava call."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    try:
        await run_in_threadpool(strava.fetch_details_now, user.id, activity.strava_id)
    except strava.EditError as error:
        if error.code == "edit_rate_limited":
            followups.pause_details(queue.connection)  # details jobs wait instead of asking
        code, detail = strava.EDIT_ERROR_STATUS[error.code]
        raise HTTPException(code, detail) from None
    await session.refresh(activity)
    return await activities.detail(session, user, activity)


@router.post("/{activity_id}/details-job", status_code=status.HTTP_202_ACCEPTED)
async def queue_details(
    activity_id: uuid.UUID, session: SessionDep, user: CurrentUser, queue: QueueDep
) -> JobAccepted:
    """Like `fetch-details`, as a background job: returns at once with the job (poll
    `GET /jobs/{job_id}`). It takes a start time like a backfill's (20 seconds after the last
    one given out, within `STRAVA_DETAILS_PER_DAY`), so it may be `scheduled`, and if Strava's
    rate limit is used up it tries again after 15 minutes, 30, then an hour. While one is
    pending for this activity, that one is returned (`already_queued`). 429 when every start
    time for the next two days is taken."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    try:
        queued = await run_in_threadpool(followups.request_details, queue, activity.id, user.id)
    except followups.NoDetailsSlotError:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Background full details are booked for the next two days; try again later",
        ) from None
    return JobAccepted(
        job_id=queued.job_id, status=queued.status, already_queued=not queued.created
    )


DryRun = Annotated[
    bool,
    Query(
        description="Check everything and answer as it would, changing nothing: nothing "
        "stored, nothing sent to Strava (for a sample notification's buttons)."
    ),
]


def _refused(code: str) -> HTTPException:
    status_code, detail = strava.EDIT_ERROR_STATUS[code]
    return HTTPException(status_code, detail)


# How the API reports each push.resend_refusal.
RESEND_REFUSALS = {
    "sport": (status.HTTP_422_UNPROCESSABLE_CONTENT, "Its sport type gets no notifications."),
    "no_presets": (
        status.HTTP_409_CONFLICT,
        "Nothing to offer: you have no name presets for its sport type.",
    ),
    "off": (status.HTTP_503_SERVICE_UNAVAILABLE, "This server isn't sending notifications."),
    "no_device": (status.HTTP_409_CONFLICT, "None of your phones can get notifications."),
}


@router.post("/{activity_id}/notify", status_code=status.HTTP_202_ACCEPTED)
async def notify_again(
    activity_id: uuid.UUID, session: SessionDep, user: CurrentUser, queue: QueueDep
) -> JobAccepted:
    """Send this activity's notifications to your phones again, as a new one's (not a sample:
    its buttons change it). Any age, even with notifications for new activities off, and
    everything its sport gets is offered, whatever kinds you turned off; it counts as the last
    one sent of each kind. Follow it with `GET /jobs/{job_id}`: `sent`, or why not (as for a
    new activity's: `not_eligible` for a workout without presets).

    While one for it is pending, that one is returned (`already_queued`). 422 for a sport that
    gets none (runs, workouts and yoga do), 503 while this server can't send notifications,
    409 without a phone that has a push token, or for a workout whose sport type has no name
    presets (nothing to offer)."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    if refusal := await push.resend_refusal(session, user, activity):
        code, detail = RESEND_REFUSALS[refusal]
        raise HTTPException(code, detail)
    job = await run_in_threadpool(followups.queue_push_again, queue, activity.id, user.id)
    return JobAccepted(job_id=job.job_id, status=job.status, already_queued=not job.created)


@router.post("/{activity_id}/rename")
async def rename_activity(
    activity_id: uuid.UUID,
    body: ActivityRename,
    session: SessionDep,
    user: CurrentUser,
    dry_run: DryRun = False,
) -> ActivityDetail:
    """Rename an activity, on Strava and here (`strava: true`, the default) or here only.

    On Strava it also adds `Updated by terminator v<version>` to the end of the description
    (replacing an earlier such line), and needs the `activity:write` permission: link again
    with it (`GET /strava/connect?write=true`), or you get 403. If Strava refuses, nothing
    changes here. A rename here only is kept in `local_name`, which syncs never change;
    renaming on Strava (or giving Strava's own name back) clears it.

    With `preset: true` the name must be one of your name presets (of any sport type; 422
    otherwise), and the activity is linked to it (`preset_name`); without, any link is cleared.

    The name is tidied first: single spaces, no line breaks or control characters, and no
    whitespace or invisible characters (zero-width spaces, bidi marks) at either end. 422 if
    nothing is left.

    With `dry_run=true` every check runs (the activity, the name, the preset, a linked Strava
    account with the write permission) and the answer is the activity as it would be, or the
    same error, but nothing changes: nothing is stored or sent to Strava. Strava itself isn't
    asked, so what only Strava can refuse (the activity deleted there) isn't checked, and the
    description shown has the note added to the one stored here.
    """
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    name = names.tidy(body.name)
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The name is blank")
    if body.preset:
        preset = presets.find(user, name)
        if preset is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "That isn't one of your name presets."
            )
        name = preset
    if dry_run:
        if body.strava and (refusal := await activities.edit_refusal(session, user.id)):
            raise _refused(refusal)
        changes = activities.renamed(activity, name, preset=body.preset, on_strava=body.strava)
        return await activities.preview(session, user, activity, changes)
    if not body.strava:
        await activities.rename_locally(session, activity, name, body.preset)
    else:
        strava_id = activity.strava_id
        try:
            await run_in_threadpool(
                strava.rename_activity_now, user.id, strava_id, name, body.preset
            )
        except strava.EditError as error:
            code, detail = strava.EDIT_ERROR_STATUS[error.code]
            raise HTTPException(code, detail) from None
    await session.refresh(activity)
    return await activities.detail(session, user, activity)


@router.patch("/{activity_id}")
async def edit_activity(
    activity_id: uuid.UUID,
    body: ActivityEdit,
    session: SessionDep,
    user: CurrentUser,
    queue: QueueDep,
    dry_run: DryRun = False,
) -> ActivityDetail:
    """Change an activity on Strava: sport type, gear, description, commute or trainer.
    Leave out what you don't change. (Rename with `POST /{activity_id}/rename`.)

    Removing gear takes `remove_gear: true`, and only works while "Allow removing gear" is on
    in Settings (403 otherwise); `gear_id: null` is refused, so nothing removes it by accident.

    Like renaming, it needs the `activity:write` permission (403 without it), adds
    `Updated by terminator v<version>` to the end of the description, and stores what Strava
    returns. If Strava refuses, nothing changes here. 422 for an unknown sport type or gear.

    With `dry_run=true` every check runs (as for a rename's) and the answer is the activity as
    it would be, or the same error, but nothing changes or is sent to Strava, and no gear is
    fetched again.
    """
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    sent = body.model_dump(exclude_unset=True)
    remove_gear = sent.pop("remove_gear", False)
    if "gear_id" in sent and (sent["gear_id"] is None or remove_gear):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "To remove the gear send remove_gear: true (without gear_id).",
        )
    if "gear_id" in sent and sent["gear_id"] == activity.gear_id:
        del sent["gear_id"]  # its gear already: nothing to change (even if not stored here)
    if remove_gear:
        sent["gear_id"] = strava.NO_GEAR
    changes = strava.ActivityChanges(**{k: v for k, v in sent.items() if v is not None})
    if problem := await activities.check_changes(session, user, changes):
        code = (
            status.HTTP_403_FORBIDDEN
            if problem == activities.GEAR_REMOVAL_OFF
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(code, problem)
    if dry_run:
        if refusal := await activities.edit_refusal(session, user.id):
            raise _refused(refusal)
        return await activities.preview(
            session, user, activity, activities.edited(activity, changes)
        )
    try:
        moved = await run_in_threadpool(
            strava.edit_activity_now, user.id, activity.strava_id, changes
        )
    except strava.EditError as error:
        code, detail = strava.EDIT_ERROR_STATUS[error.code]
        raise HTTPException(code, detail) from None
    if moved:  # both gear's distances changed on Strava: fetch them again, in jobs
        await run_in_threadpool(followups.queue_gear, user.id, moved, queue)
    await session.refresh(activity)
    return await activities.detail(session, user, activity)
