"""Apple's push service (APNs): one notification to one device, over HTTP/2.

Sync (httpx), for jobs only (see services/push.py), and the `apns-check` command. Every
request is a POST to /3/device/<device token>, signed in with a provider token: a JWT (ES256)
made from the APNS_KEY settings. Apple wants it reused, and renewed no more often than every
20 minutes and no less than every 60 (it answers TooManyProviderTokenUpdates or
ExpiredProviderToken otherwise). So there's one token per WINDOW_S of the clock, dated the
window's start: the first process to need it makes it and stores it in Redis with SET NX
(encrypted: it signs in as the app), and every other process, the command line included, uses
that one. Tokens change only every WINDOW_S, however many jobs run at once or retry. Only if
Redis loses it (or can't be reached) can one be made sooner; Apple then answers
TooManyProviderTokenUpdates, the job is retried later, and the next window's token works.

What Apple answers decides what happens next (`send`):

- 200: sent;
- a device token Apple doesn't know (410 Unregistered, 400 BadDeviceToken or
  DeviceTokenNotForTopic): `unregistered`, and the caller forgets it (the app was deleted, or
  the token belongs to another build);
- the key refused (403 InvalidProviderToken, a key that can't be read): `auth_failed`, which
  retrying won't fix: the settings are wrong;
- any other 4xx: `refused` (a payload Apple won't take), not retried;
- 429, 5xx, or no answer: raises ApnsUnavailableError, so the job retries later.

Never log a device token or a request URL (it holds the token); httpx's errors hold the URL,
so they're never passed on (raised `from None`).
"""

import contextlib
import json
import re
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx
import jwt
import structlog
from cryptography.fernet import InvalidToken
from redis import Redis
from redis.exceptions import RedisError, WatchError

from app.core.config import Settings, get_settings
from app.core.security import decrypt, encrypt

log = structlog.get_logger(__name__)

PRODUCTION = "https://api.push.apple.com"
SANDBOX = "https://api.sandbox.push.apple.com"
TIMEOUT_S = 10.0
TOKEN_KEY = "apns:provider-token:"  # noqa: S105 (a Redis key name), + key id and window
WINDOW_S = 40 * 60  # between Apple's 20 and 60 minutes
# APNs device tokens are hex (64 characters today; Apple says not to assume the length).
DEVICE_TOKEN = re.compile(r"[0-9a-fA-F]{16,200}")
PAYLOAD_MAX = 4096  # bytes, for alerts
UNREGISTERED = frozenset({"BadDeviceToken", "DeviceTokenNotForTopic", "Unregistered"})


class Result(StrEnum):
    sent = "sent"
    unregistered = "unregistered"
    refused = "refused"
    auth_failed = "auth_failed"


@dataclass(frozen=True)
class Answer:
    result: Result
    reason: str | None = None  # Apple's reason, e.g. "BadDeviceToken" (a fixed set of words)


class ApnsUnavailableError(Exception):
    """APNs couldn't take it now (429, 5xx, no answer): try again later."""


def configured() -> bool:
    return get_settings().push_configured


def new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """An HTTP/2 client for APNs. `transport` is for tests. No proxies from the environment,
    no redirects (APNs never sends one)."""
    return httpx.Client(
        http2=True,
        timeout=TIMEOUT_S,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


def _key(settings: Settings) -> str:
    assert settings.apns_key is not None
    # An env file can't hold line breaks easily, so \n may stand in for them.
    return settings.apns_key.get_secret_value().replace("\\n", "\n").strip()


def make_token(settings: Settings | None = None, now: float | None = None) -> str:
    """A new provider token. Raises ValueError if the key can't be read."""
    settings = settings or get_settings()
    try:
        return jwt.encode(
            {"iss": settings.apns_team_id, "iat": int(now if now is not None else time.time())},
            _key(settings),
            algorithm="ES256",
            headers={"kid": settings.apns_key_id},
        )
    except (ValueError, TypeError, jwt.PyJWTError):
        raise ValueError("APNS_KEY isn't an ES256 private key (the .p8 file's contents)") from None


def _token_key(window: int) -> str:
    return f"{TOKEN_KEY}{get_settings().apns_key_id or ''}:{window}"


def provider_token(redis: Redis | None, now: float | None = None) -> str:
    """This window's provider token: the one in Redis, or a new one stored there unless another
    process stored one first (then that one). Without Redis, a new one each time."""
    settings = get_settings()
    window = int((now if now is not None else time.time()) // WINDOW_S)
    key = _token_key(window)
    if redis is not None:
        with contextlib.suppress(RedisError):
            held = _read(redis, key)
            if held:
                return held
    token = make_token(settings, now=window * WINDOW_S)
    if redis is not None:
        with contextlib.suppress(RedisError):
            if not redis.set(key, encrypt(token), ex=WINDOW_S + 60, nx=True):
                held = _read(redis, key)  # another process made this window's first
                if held:
                    return held
    return token


def _read(redis: Redis, key: str) -> str | None:
    """The token stored under `key`. One that can't be decrypted (stored before
    TOKEN_ENCRYPTION_KEY changed) is deleted, so the next one made takes its place for everyone,
    rather than each caller making its own beside it."""
    held = redis.get(key)
    if not held:
        return None
    try:
        return decrypt(held.decode() if isinstance(held, bytes) else str(held))
    except (InvalidToken, ValueError):
        with redis.pipeline() as pipe:  # only if it's still that one
            try:
                pipe.watch(key)  # type: ignore[no-untyped-call]
                if pipe.get(key) == held:
                    pipe.multi()
                    pipe.delete(key)
                    pipe.execute()
            except WatchError:
                pass  # replaced meanwhile: leave the new one
        return None


def forget_token(redis: Redis | None, now: float | None = None) -> None:
    """Drop this window's token (Apple refused it: the settings may be fixed meanwhile)."""
    if redis is None:
        return
    window = int((now if now is not None else time.time()) // WINDOW_S)
    with contextlib.suppress(RedisError):
        redis.delete(_token_key(window))


def encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


def send(
    client: httpx.Client,
    redis: Redis | None,
    device_token: str,
    payload: dict[str, Any],
    *,
    sandbox: bool,
    collapse_id: str | None = None,
    expires_in_s: int = 86400,
) -> Answer:
    """Send one alert to one device. See the module docstring for what each answer means;
    raises ApnsUnavailableError when it's worth trying again later."""
    settings = get_settings()
    if not DEVICE_TOKEN.fullmatch(device_token):
        return Answer(Result.unregistered, "BadDeviceToken")  # never a URL of it
    body = encode(payload)
    if len(body) > PAYLOAD_MAX:
        return Answer(Result.refused, "PayloadTooLarge")
    url = f"{SANDBOX if sandbox else PRODUCTION}/3/device/{device_token}"
    headers = {
        "apns-topic": settings.apns_topic or "",
        "apns-push-type": "alert",
        "apns-priority": "10",
        "apns-expiration": str(int(time.time()) + expires_in_s),
    }
    if collapse_id:
        headers["apns-collapse-id"] = collapse_id[:64]
    try:
        token = provider_token(redis)
    except ValueError:
        log.error("apns.bad_key")
        return Answer(Result.auth_failed, "BadKey")
    try:
        response = client.post(
            url, content=body, headers={**headers, "authorization": f"bearer {token}"}
        )
    except httpx.HTTPError as e:
        log.warning("apns.unreachable", error=type(e).__name__)
        raise ApnsUnavailableError(type(e).__name__) from None
    status = response.status_code
    if status == 200:
        return Answer(Result.sent)
    reason = _reason(response)
    log.info("apns.answer", status=status, reason=reason)
    if status == 410 or reason in UNREGISTERED:
        return Answer(Result.unregistered, reason)
    if reason == "ExpiredProviderToken":
        # Ours are never an hour old, so the clocks disagree: try again later, never by making
        # tokens faster than Apple allows.
        raise ApnsUnavailableError(f"{status} {reason}")
    if status == 403:
        forget_token(redis)  # a refused token isn't kept: the settings may be fixed meanwhile
        return Answer(Result.auth_failed, reason)
    if status == 429 or status >= 500:
        # TooManyProviderTokenUpdates included: the token is kept, and works once it's due.
        raise ApnsUnavailableError(f"{status} {reason}")
    return Answer(Result.refused, reason)


def _reason(response: httpx.Response) -> str | None:
    try:
        reason = response.json().get("reason")
    except ValueError:
        return None
    # Apple's reasons are single words; anything else isn't logged.
    return reason if isinstance(reason, str) and reason.isalnum() and len(reason) < 64 else None


# A made-up device token for `check`: Apple answers BadDeviceToken to it once the key is
# accepted, and InvalidProviderToken (403) if it isn't.
CHECK_TOKEN = "0" * 64


def check(client: httpx.Client, redis: Redis | None, *, sandbox: bool) -> Answer:
    """Whether Apple takes the APNs settings, without a phone: send to a made-up device token,
    with the worker's token (`redis`), so a check doesn't renew it too soon.
    `unregistered` (BadDeviceToken) means the key, key id, team id and topic were accepted;
    `auth_failed` means they weren't."""
    return send(client, redis, CHECK_TOKEN, {"aps": {"alert": "check"}}, sandbox=sandbox)
