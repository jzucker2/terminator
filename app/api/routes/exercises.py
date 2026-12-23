"""Exercises and yoga poses: a built-in library, with your own beside it."""

import datetime as dt
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser, SessionDep
from app.models.exercise import (
    Equipment,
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
from app.models.workout import ExerciseProgress
from app.services import exercises, paging, workout_progress

router = APIRouter(prefix="/exercises", tags=["exercises"])


def _refused(error: exercises.ExerciseError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error))


NOT_FOUND = "Exercise not found"


@router.get("")
async def list_exercises(
    session: SessionDep,
    user: CurrentUser,
    q: Annotated[str, Query(max_length=100)] = "",
    kind: ExerciseKind | None = None,
    category: ExerciseCategory | None = None,
    muscle: Muscle | None = None,
    equipment: Equipment | None = None,
    level: ExerciseLevel | None = None,
    source: ExerciseSource | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: Annotated[str | None, Query(max_length=8000, description=paging.CURSOR_HELP)] = None,
) -> ExerciseList:
    """The library's exercises and poses and your own, by name. `q` searches their names
    (Sanskrit and other names too, accents and hyphens aside), closest first; `muscle` finds
    those that work it most or as a helper; `source`: `library`, `customized` (the library's
    with your changes) or `own`. `total` counts every match.

    Page with `next_cursor` (send it as `cursor`, with the same filters) rather than `offset`,
    so one added, renamed or deleted while you page doesn't make another repeat or be skipped.
    One renamed meanwhile may itself come twice or not at all: keep them by `id`, and
    `GET /changes`, with a cursor from before you started, has it."""
    filters = exercises.ExerciseFilters(
        q=q,
        kind=kind,
        category=category,
        muscle=muscle,
        equipment=equipment,
        level=level,
        source=source,
    )
    if cursor is not None and offset:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Send cursor or offset, not both"
        )
    try:
        return await exercises.find(session, user.id, filters, limit, offset, cursor=cursor)
    except paging.CursorError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Not a cursor this server gave"
        ) from None


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Added before, with this `client_id`: that one, unchanged"}},
)
async def create_exercise(
    body: ExerciseCreate, session: SessionDep, user: CurrentUser, response: Response
) -> ExercisePublic:
    """Add an exercise or a pose of your own (`kind`; only `name` is required). At most 500
    added or changed. 422 otherwise.

    `client_id` (optional, up to 100 characters) makes it safe to send again: give each new one
    its own, and send the same one on a retry. If you have one with it already, that one is
    returned with 200 and nothing is stored, whatever the rest says."""
    try:
        item, new = await exercises.create(session, user.id, body)
    except exercises.ExerciseError as error:
        raise _refused(error) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return item


@router.get("/{exercise_id}")
async def read_exercise(
    exercise_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> ExercisePublic:
    """An exercise or a pose, with your changes if you made any."""
    item = await exercises.get(session, user.id, exercise_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return item


@router.get("/{exercise_id}/progress")
async def read_exercise_progress(
    exercise_id: uuid.UUID,
    session: SessionDep,
    user: CurrentUser,
    first: Annotated[dt.date | None, Query(description="Done on this day or later")] = None,
    last: Annotated[dt.date | None, Query(description="Done on this day or earlier")] = None,
) -> ExerciseProgress:
    """How it has gone in your workouts: the best sets (`heaviest`, `one_rep_max`,
    `most_reps`, `longest`; null without one), and what you did each day, oldest first.

    `one_rep_max_kg` is an estimate of the most you could lift once: weight x (1 + reps / 30)
    (Epley's), from sets of 2 to 12 reps; a single counts as it is."""
    if await exercises.get(session, user.id, exercise_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return await workout_progress.progress(session, user.id, exercise_id, first, last)


@router.patch("/{exercise_id}")
async def update_exercise(
    exercise_id: uuid.UUID, body: ExerciseUpdate, session: SessionDep, user: CurrentUser
) -> ExercisePublic:
    """Change the fields given. One of the library's keeps its id and becomes `customized`,
    for you only."""
    try:
        item = await exercises.update(session, user.id, exercise_id, body)
    except exercises.ExerciseError as error:
        raise _refused(error) from None
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return item


@router.delete("/{exercise_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_exercise(exercise_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> None:
    """Delete one of your own, for good. One of the library's goes back to how it came: your
    changes to it are deleted (without any, nothing changes)."""
    if not await exercises.delete(session, user.id, exercise_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
