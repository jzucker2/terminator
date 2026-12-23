"""Routines: exercises and poses in order, with the sets to aim for, to log a workout from."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser, SessionDep
from app.models.routine import (
    RoutineCreate,
    RoutineList,
    RoutinePublic,
    RoutineSource,
    RoutineUpdate,
)
from app.services import routines

router = APIRouter(prefix="/routines", tags=["routines"])

NOT_FOUND = "Routine not found"


def _refused(error: routines.RoutineError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error))


@router.get("")
async def list_routines(
    session: SessionDep,
    user: CurrentUser,
    source: Annotated[
        RoutineSource | None, Query(description="Only yours, or only the built-in ones")
    ] = None,
) -> RoutineList:
    """Every routine with its entries: yours by name, then the built-in ones."""
    return RoutineList(items=await routines.find(session, user.id, source))


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Added before, with this `client_id`: that one, unchanged"}},
)
async def create_routine(
    body: RoutineCreate, session: SessionDep, user: CurrentUser, response: Response
) -> RoutinePublic:
    """Add a routine: `entries` in order, as a workout's (`POST /workouts`), with the `sets` to
    aim for. To change a built-in one, add your own copy of it. At most 50 entries of 20 sets,
    and 100 routines. 422 otherwise.

    `workout_id`, instead of `entries` (422 with both, even an empty list), saves one of your
    workouts as a routine: its exercises with the sets and notes you logged.

    `client_id` (optional, up to 100 characters) makes it safe to send again: give each new
    routine its own, and send the same one on a retry. If you have one with it already, that one
    is returned with 200 and nothing is stored, whatever the rest says."""
    try:
        routine, new = await routines.create(session, user.id, body)
    except routines.RoutineError as error:
        raise _refused(error) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return routine


@router.get("/{routine_id}")
async def read_routine(
    routine_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> RoutinePublic:
    """A routine and its entries. To log a workout from it: `POST /workouts` with its id as
    `routine_id`."""
    routine = await routines.get(session, user.id, routine_id)
    if routine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return routine


@router.patch("/{routine_id}")
async def update_routine(
    routine_id: uuid.UUID, body: RoutineUpdate, session: SessionDep, user: CurrentUser
) -> RoutinePublic:
    """Change the fields given. `entries` replaces all of them: send the whole list, in order.
    An entry whose exercise you've deleted can stay. A built-in one can't be changed (422)."""
    try:
        routine = await routines.update(session, user.id, routine_id, body)
    except routines.RoutineError as error:
        raise _refused(error) from None
    if routine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return routine


@router.delete("/{routine_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_routine(routine_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> None:
    """Delete one of yours, for good. Workouts logged from it stay. A built-in one can't be
    deleted (422)."""
    try:
        removed = await routines.remove(session, user.id, routine_id)
    except routines.RoutineError as error:
        raise _refused(error) from None
    if not removed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
