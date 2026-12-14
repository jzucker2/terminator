"""Logging the phone app in with a QR code (docs: accounts.md, "Logging in with a QR code").

A user who's logged in in the browser asks for a pairing code (their password again first, in
the GUI). The code goes into a QR code with the server's address, as a `terminator://pair`
link (`pair_link`), which the phone app reads and sends to `POST /auth/device-pair`, getting
device tokens as from `/auth/device-login`. A code works once, for `TTL_S`, and only while
the user's logins are those of when it was made (`session_epoch`: "log out everywhere" and a
new password end it). Only its hash is kept, in Redis; a new code replaces the user's last.
The link's format is the iOS app's contract: bump `LINK_VERSION` for a change that could
break the app, and keep the docs in step.
"""

import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from urllib.parse import urlencode

import segno
from markupsafe import Markup
from redis import Redis

LINK_VERSION = 1
# How long a code works, once made.
TTL_S = 5 * 60
# Crockford's base32 (no I, L, O or U: nothing to misread when typed by hand).
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
GROUPS, GROUP_LEN = 3, 4  # XXXX-XXXX-XXXX: 60 bits
PREFIX = "pairing:"


@dataclass(frozen=True)
class Pairing:
    code: str  # shown once, never stored
    link: str  # what the QR code holds


def _key(code: str) -> str:
    return PREFIX + "code:" + hashlib.sha256(normalize(code).encode()).hexdigest()


def _user_key(user_id: uuid.UUID) -> str:
    return f"{PREFIX}user:{user_id}"


def normalize(code: str) -> str:
    """A code as typed or read: case, spaces and dashes don't matter."""
    return "".join(c for c in code.upper() if c.isalnum())


def new_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(GROUPS * GROUP_LEN))
    return "-".join(raw[i : i + GROUP_LEN] for i in range(0, len(raw), GROUP_LEN))


def pair_link(server: str, code: str) -> str:
    """The QR code's contents: terminator://pair?v=1&server=<address>&code=<code>."""
    query = urlencode({"v": LINK_VERSION, "server": server.rstrip("/"), "code": code})
    return f"terminator://pair?{query}"


def create(redis: Redis, user_id: uuid.UUID, session_epoch: int, server: str) -> Pairing:
    """A new code for the user, replacing their last one: only the newest works (`redeem`
    checks, so two made at once can't both), and the one it replaced is deleted too."""
    code = new_code()
    key = _key(code)
    value = json.dumps({"user_id": str(user_id), "epoch": session_epoch})
    pipe = redis.pipeline()  # a transaction: the code exists before it's the newest
    pipe.set(key, value, ex=TTL_S)
    pipe.set(_user_key(user_id), key, ex=TTL_S, get=True)  # swapped in one step
    _, old = pipe.execute()
    if old is not None and _text(old) != key:
        redis.delete(_text(old))
    return Pairing(code=code, link=pair_link(server, code))


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


@dataclass(frozen=True)
class Claim:
    user_id: uuid.UUID
    session_epoch: int


def redeem(redis: Redis, code: str) -> Claim | None:
    """Use a code up: whose it was and their logins' epoch then, or None if it's unknown,
    used, expired, or no longer the user's newest. Only the first of two at once gets it
    (GETDEL)."""
    if len(normalize(code)) != GROUPS * GROUP_LEN:
        return None
    key = _key(code)
    raw = redis.getdel(key)
    if raw is None:
        return None
    found = json.loads(raw)
    user_id = uuid.UUID(found["user_id"])
    # A newer code replaced it, even one made at the same moment, whose create didn't see it.
    # (The pointer to the newest is left to expire: deleting it here could orphan a code made
    # meanwhile.)
    newest = redis.get(_user_key(user_id))
    if newest is None or _text(newest) != key:
        return None
    return Claim(user_id=user_id, session_epoch=int(found["epoch"]))


def qr_svg(link: str) -> Markup:
    """The QR code for a link, as inline SVG (dark on white, whatever the page's colours, so
    every camera reads it), scaled by CSS."""
    svg = segno.make(link, error="m").svg_inline(
        scale=1,
        dark="#000",
        light="#fff",
        border=4,
        omitsize=True,
        svgclass="qr",
        lineclass=None,
        title="QR code: scan it with the phone app to log it in",
    )
    return Markup(svg)  # noqa: S704 (segno's own markup, from our link)
