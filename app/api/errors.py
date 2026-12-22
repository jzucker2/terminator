"""How the API answers a request that isn't valid (422)."""

import math
from typing import Any

from fastapi import Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response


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
