"""How the API answers a request that isn't valid (422)."""

import math
from typing import Any

from fastapi import Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from psycopg import DataError
from psycopg.errors import ForeignKeyViolation, UntranslatableCharacter
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException


def _sendable(value: Any) -> Any:
    """What was sent, as it can be sent back: JSON has no infinity (what 1e999 is read as), and
    half of a surrogate pair isn't text."""
    if isinstance(value, dict):
        return {_sendable(k): _sendable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sendable(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode()
    return value


async def invalid_request(request: Request, exc: Exception) -> Response:
    """FastAPI's own answer, except that it holds what was sent, which it can't always write:
    that would be a 500."""
    assert isinstance(exc, RequestValidationError)
    # A body that isn't JSON is there as bytes, which may not be UTF-8.
    as_text = {bytes: lambda sent: sent.decode("utf-8", "backslashreplace")}
    return JSONResponse(
        {"detail": _sendable(jsonable_encoder(exc.errors(), custom_encoder=as_text))},
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )


def _holds_nul(error: BaseException | None) -> bool:
    """Whether the database refused a value for a NUL character (`\\u0000`), which Postgres can't
    store: psycopg says so for text, and Postgres itself for JSON."""
    return isinstance(error, UntranslatableCharacter) or (
        isinstance(error, DataError) and "NUL (0x00)" in str(error)
    )


def _owner_gone(error: BaseException | None) -> bool:
    """Whether the database refused a row because the user it's for isn't there."""
    return isinstance(error, ForeignKeyViolation) and (error.diag.constraint_name or "").endswith(
        "_user_id_fkey"
    )


async def account_gone(request: Request, exc: Exception) -> Response:
    """The user was deleted while the request ran: answered as their next request will be, as
    not logged in (on a page of the web app's, when it's on)."""
    gone = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "This account was deleted.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    answer: Response = await request.app.exception_handlers[HTTPException](request, gone)
    return answer


async def refused_by_database(request: Request, exc: Exception) -> Response:
    """Text with a NUL in it is the sender's mistake, so it's answered as any invalid request
    is, wherever it was sent. A row for a user whose account was deleted while the request ran is
    answered as the next request will be: they aren't logged in. Any other database error stays
    a 500.

    Checked here rather than on the way in, because some text may hold one: names are tidied
    of control characters (services/names.py), and what's never stored doesn't matter."""
    assert isinstance(exc, DBAPIError)
    if _owner_gone(exc.orig):
        return await account_gone(request, exc)
    if not _holds_nul(exc.orig):
        raise exc
    problem = {
        "type": "nul_character",
        "loc": ("request",),
        "msg": "Text can't contain a NUL character (\\u0000).",
        "input": None,
    }
    # The web app has its own (a page rather than JSON): whichever is on answers.
    answer = request.app.exception_handlers[RequestValidationError]
    response: Response = await answer(request, RequestValidationError([problem]))
    return response
