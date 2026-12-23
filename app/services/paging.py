"""Cursors for paging through a list newest first (keyset paging): where the last page ended,
as its last row's time and id, so the next page starts right after it whatever was added or
deleted meanwhile, and rows sharing a time (a smart scale's weight, body fat and BMI, measured
at the same instant) are never split between pages and lost.

Lists in another order (workouts, exercises) use `encode_key`: the last row's values of whatever
they're ordered by, and which list it's from.

A cursor is opaque to clients: base64url of a little JSON. Anything that doesn't decode is a
`CursorError`, which routes answer with 422.
"""

import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any


class CursorError(ValueError):
    """A cursor this server didn't give out (or a mangled one)."""


@dataclass(frozen=True)
class Cursor:
    when: datetime | None  # the last row's time (an activity without a start time: None)
    id: uuid.UUID  # and its id, which orders rows sharing a time


CURSOR_HELP = (
    "A page's next cursor (`next_cursor`, or the `Link` header's next page): the page right "
    "after it, whatever was added or deleted meanwhile. Opaque; not with `offset`."
)


def encode(when: datetime | None, row_id: uuid.UUID) -> str:
    data = {"t": when.isoformat() if when is not None else None, "id": str(row_id)}
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode(cursor: str) -> Cursor:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        when = data["t"]
        parsed = datetime.fromisoformat(when) if when is not None else None
        if parsed is not None and parsed.tzinfo is None:
            raise CursorError("not a cursor")
        return Cursor(when=parsed, id=uuid.UUID(data["id"]))
    # AttributeError: uuid.UUID given a number or a list rather than a string.
    except (binascii.Error, UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError):
        raise CursorError("not a cursor") from None


def encode_key(name: str, *key: str | int) -> str:
    """Where a page of the list called `name` ended: its last row's place in the order."""
    raw = json.dumps({"of": name, "key": key}, separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_key(name: str, cursor: str, *types: type) -> list[Any]:
    """The key `encode_key` was given, each part of its type. Raises CursorError."""
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        key = data["key"]
        if data["of"] == name and [type(part) for part in key] == list(types):
            return list(key)
    except (binascii.Error, UnicodeDecodeError, ValueError, KeyError, TypeError):
        pass
    raise CursorError("not a cursor")


def key_id(text: str) -> uuid.UUID:
    """An id in a key, only as `str` writes it: the order compares it as text. Raises
    CursorError."""
    try:
        found = uuid.UUID(text)
    except ValueError:
        raise CursorError("not a cursor") from None
    if str(found) != text:
        raise CursorError("not a cursor")
    return found
