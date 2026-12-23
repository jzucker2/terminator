"""Workouts you logged: what you did, exercise by exercise, on its own or for an activity."""

import datetime as dt
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser, SessionDep
from app.models.exercise import Muscle
from app.models.strava import Period
from app.models.user import WeekStart
from app.models.workout import (
    WorkoutCreate,
    WorkoutList,
    WorkoutPublic,
    WorkoutTotals,
    WorkoutUpdate,
)
from app.services import paging, workout_progress, workouts

router = APIRouter(prefix="/workouts", tags=["workouts"])


def _refused(error: workouts.WorkoutError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error))


NOT_FOUND = "Workout not found"


@router.get("")
async def list_workouts(
    session: SessionDep,
    user: CurrentUser,
    first: Annotated[dt.date | None, Query(description="Done on this day or later")] = None,
    last: Annotated[dt.date | None, Query(description="Done on this day or earlier")] = None,
    activity_id: Annotated[uuid.UUID | None, Query(description="This activity's")] = None,
    exercise_id: Annotated[
        uuid.UUID | None, Query(description="With this exercise or pose in it")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: Annotated[str | None, Query(max_length=500, description=paging.CURSOR_HELP)] = None,
) -> WorkoutList:
    """Your workouts, latest day first, each with its entries. `total` counts every match.

    Page with `next_cursor` (send it as `cursor`, with the same filters) rather than `offset`,
    so one added, moved or deleted while you page doesn't make another repeat or be skipped. One
    whose day changes meanwhile may itself come twice or not at all: keep them by `id`, and
    `GET /changes`, with a cursor from before you started, has it."""
    filters = workouts.WorkoutFilters(first, last, activity_id, exercise_id)
    if cursor is not None and offset:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Send cursor or offset, not both"
        )
    try:
        return await workouts.find(session, user.id, filters, limit, offset, cursor=cursor)
    except paging.CursorError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Not a cursor this server gave"
        ) from None


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Added before, with this `client_id`: that one, unchanged"}},
)
async def create_workout(
    body: WorkoutCreate, session: SessionDep, user: CurrentUser, response: Response
) -> WorkoutPublic:
    """Log a workout: `entries` in the order you did them, each an exercise or a pose
    (`exercise_id`, from `GET /exercises`) with its `sets` (`reps`, `duration_s` or both, and
    `weight_kg` unless it's body weight). Nothing is required.

    `routine_id`, instead of `entries` (422 with both, even an empty list), copies a routine's
    (`GET /routines`) with their sets and notes, and its name unless you give one: change what
    went differently after.

    `activity_id` attaches it to one of your activities, which can have one workout; it's kept
    without it if the activity is deleted. `done_on`: the activity's day if left out, or today
    (in your time zone); never after today. At most 100 entries of 100 sets, and 10,000
    workouts. 422 otherwise.

    `client_id` (optional, up to 100 characters) makes it safe to send again: give each new
    workout its own, and send the same one on a retry. If you have one with it already, that one
    is returned with 200 and nothing is stored, whatever the rest says."""
    try:
        workout, new = await workouts.create(session, user.id, body)
    except workouts.WorkoutError as error:
        raise _refused(error) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return workout


# Before /{workout_id}, which would try to read it as an id.
@router.get("/totals")
async def workout_totals(
    session: SessionDep,
    user: CurrentUser,
    period: Period = Period.month,
    first: Annotated[dt.date | None, Query(description="Done on this day or later")] = None,
    last: Annotated[dt.date | None, Query(description="Done on this day or earlier")] = None,
    exercise_id: Annotated[
        uuid.UUID | None, Query(description="Only this exercise or pose, deleted or not")
    ] = None,
    muscle: Annotated[
        Muscle | None, Query(description="Only exercises and poses that work this most")
    ] = None,
    week_start: Annotated[
        WeekStart | None, Query(description="First day of a week; default: your preference")
    ] = None,
) -> WorkoutTotals:
    """Sets, reps, volume (reps by weight, in kg) and time from your workouts: per week, month
    or year (`buckets`, oldest first, empty ones left out), and over all of it per muscle and
    per exercise, most volume first.

    A set without a weight is in `sets` and `reps` but adds no volume. An exercise counts in
    full for each muscle it works most (as you have it now), so `muscles` add up to more than
    `total`; sets where a muscle only helps are its `helped_sets`."""
    filters = workout_progress.TotalsFilters(first, last, exercise_id, muscle)
    return await workout_progress.totals(
        session, user.id, period, filters, week_start or user.week_start
    )


@router.get("/{workout_id}")
async def read_workout(
    workout_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> WorkoutPublic:
    """A workout and its entries."""
    workout = await workouts.get(session, user.id, workout_id)
    if workout is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return workout


@router.patch("/{workout_id}")
async def update_workout(
    workout_id: uuid.UUID, body: WorkoutUpdate, session: SessionDep, user: CurrentUser
) -> WorkoutPublic:
    """Change the fields given. `entries` replaces all of them: send the whole list, in order.
    An entry whose exercise you've deleted can stay. `activity_id: null` detaches it."""
    try:
        workout = await workouts.update(session, user.id, workout_id, body)
    except workouts.WorkoutError as error:
        raise _refused(error) from None
    if workout is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return workout


@router.delete("/{workout_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workout(workout_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> None:
    """Delete a workout and its entries, for good. Its activity stays."""
    if not await workouts.remove(session, user.id, workout_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
