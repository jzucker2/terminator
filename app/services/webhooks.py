"""Outbound webhooks: a signed POST to each URL a user set, for each of their new activities.

Users add webhooks (API `/webhooks`, or Settings > Webhooks); each gets a secret, shown once.
Follow-ups for new activities (app/worker/followups.py) queue a `send_webhook` job per webhook
and activity, which waits for that activity's weather and air quality lookups, so the POST
includes them (it still goes, without them, if a lookup fails). Delivery is sync (httpx) and
runs in jobs only; `create`, `list_webhooks` and `delete` are async, for routes.

Every request carries:

- `Terminator-Event`: `activity.created`, or `ping` (a test from Settings or the API).
- `Terminator-Delivery`: the delivery's id, the same on every retry (also `id` in the body),
  so a receiver can ignore one it has seen.
- `Terminator-Signature: t=<unix time>,v1=<hex>`: HMAC-SHA256, keyed with the webhook's
  secret, of `<t>.<body>` (the raw bytes). Receivers recompute it, compare in constant time,
  and refuse an old `t` (say, over 5 minutes), so a captured request can't be replayed.

A 2xx answer is success. Anything else (no answer within TIMEOUT_S, a redirect, which is never
followed, or any other status) fails the job, which is retried (followups.WEBHOOK_RETRY).

Webhooks may not reach private addresses (WEBHOOKS_ALLOW_PRIVATE turns that off): the host is
checked when a webhook is added and again for each delivery, and the request goes to the very
address that was checked (with the host name kept for TLS and the Host header), so a DNS
answer that changes in between can't redirect it. Never log a webhook's URL: some carry a
token in their path or query.
"""

import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from sqlmodel import Session, col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.security import decrypt, encrypt
from app.core.version import get_version
from app.models import ActivityAirQuality, ActivityWeather, StravaActivity, User, Webhook
from app.models.conditions import AirQualityPublic, WeatherPublic
from app.models.strava import ActivityPublic
from app.models.webhook import WebhookPublic

log = structlog.get_logger(__name__)

MAX_PER_USER = 10
TIMEOUT_S = 10.0
SECRET_PREFIX = "whsec_"  # noqa: S105 (a label, not a secret)
ACTIVITY_CREATED = "activity.created"
PING = "ping"
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class WebhookError(ValueError):
    """A webhook can't be added as asked (a bad or private URL, too many). The message is for
    the user."""


class DeliveryError(Exception):
    """A delivery failed. The message never holds the URL."""


# --- Addresses -------------------------------------------------------------------------


def _public(address: str) -> bool:
    """Whether an IP address is on the public internet. IPv6 forms that carry an IPv4
    address (mapped, NAT64, 6to4, Teredo) are judged by it."""
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            ip = ip.teredo[1]
    return ip.is_global and not ip.is_multicast


def resolve(host: str, port: int) -> list[str]:
    """The host's addresses (tests replace this)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


@dataclass(frozen=True)
class Target:
    url: httpx.URL  # as the user gave it
    address: str  # the IP to connect to, checked


def target(url: str) -> Target:
    """Check a webhook URL and pick the address to send to. Raises WebhookError (with a
    message for the user) for a URL that isn't http(s), has a user name or password, or whose
    host doesn't resolve or resolves to any private address (unless WEBHOOKS_ALLOW_PRIVATE).
    Every address must be public, not just one, since the connection could use any."""
    try:
        parsed = httpx.URL(url.strip())
    except httpx.InvalidURL:
        raise WebhookError("That isn't a valid URL.") from None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise WebhookError("The URL must start with https:// (or http://) and name a host.")
    if parsed.userinfo:
        raise WebhookError("Put credentials in the path or query, not before the host.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = resolve(parsed.host, port)
    except (OSError, UnicodeError):
        raise WebhookError("Couldn't find that host.") from None
    if not addresses:
        raise WebhookError("Couldn't find that host.")
    if not get_settings().webhooks_allow_private and not all(map(_public, addresses)):
        raise WebhookError(
            "That host is on a private network (or this server). Webhooks can only go to "
            "public addresses."
        )
    return Target(parsed, addresses[0])


# --- Managing webhooks (async, for routes) ---------------------------------------------


def _public_view(row: Webhook) -> WebhookPublic:
    return WebhookPublic.model_validate(row)


async def list_webhooks(session: AsyncSession, user_id: uuid.UUID) -> list[WebhookPublic]:
    rows = await session.exec(
        select(Webhook).where(Webhook.user_id == user_id).order_by(col(Webhook.created_at))
    )
    return [_public_view(r) for r in rows]


async def create(
    session: AsyncSession, user_id: uuid.UUID, url: str, description: str | None
) -> tuple[Webhook, str]:
    """Add a webhook. Returns (the row, committed; its secret, to show once). Raises
    WebhookError."""
    count = (await session.exec(select(func.count()).where(col(Webhook.user_id) == user_id))).one()
    if count >= MAX_PER_USER:
        raise WebhookError(f"You can have up to {MAX_PER_USER} webhooks.")
    checked = await run_in_threadpool(target, url)  # DNS: off the event loop
    secret = SECRET_PREFIX + secrets.token_urlsafe(32)
    row = Webhook(
        user_id=user_id,
        url=str(checked.url),
        description=(description or "").strip() or None,
        secret_enc=encrypt(secret),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    log.info("webhooks.created", user_id=str(user_id), webhook_id=str(row.id))
    return row, secret


async def get(session: AsyncSession, user_id: uuid.UUID, webhook_id: uuid.UUID) -> Webhook | None:
    """One of the user's webhooks (None for someone else's)."""
    row = await session.get(Webhook, webhook_id)
    return row if row is not None and row.user_id == user_id else None


async def delete(session: AsyncSession, user_id: uuid.UUID, webhook_id: uuid.UUID) -> bool:
    """Remove one of the user's webhooks. Deliveries still queued for it are skipped."""
    row = await get(session, user_id, webhook_id)
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    log.info("webhooks.deleted", user_id=str(user_id), webhook_id=str(webhook_id))
    return True


def ids_for(session: Session, user_id: uuid.UUID) -> list[uuid.UUID]:
    return list(session.exec(select(Webhook.id).where(Webhook.user_id == user_id)))


# --- Delivery (sync, for jobs) ---------------------------------------------------------


def activity_data(session: Session, activity: StravaActivity) -> dict[str, Any]:
    """The activity as GET /activities lists it (SI units), with its weather and air quality
    as GET /activities/{id}/conditions gives them (null if none)."""
    weather = session.exec(
        select(ActivityWeather).where(ActivityWeather.activity_id == activity.id)
    ).first()
    air = session.exec(
        select(ActivityAirQuality).where(ActivityAirQuality.activity_id == activity.id)
    ).first()
    return {
        "activity": ActivityPublic.model_validate(activity).model_dump(mode="json"),
        "weather": WeatherPublic.model_validate(weather).model_dump(mode="json")
        if weather
        else None,
        "air_quality": AirQualityPublic.model_validate(air).model_dump(mode="json")
        if air
        else None,
    }


def signature(secret: str, timestamp: int, body: bytes) -> str:
    """The Terminator-Signature header's value."""
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={digest.hexdigest()}"


def new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """A client for one delivery. `transport` is for tests. No redirects (one could lead
    anywhere, past the address check), no proxies from the environment (the request must go to
    the checked address), and a fresh connection each time (connections are pooled by address,
    and two webhooks can share one with different host names)."""
    return httpx.Client(
        timeout=TIMEOUT_S, follow_redirects=False, trust_env=False, transport=transport
    )


def _post(checked: Target, headers: dict[str, str], body: bytes) -> int:
    """POST to the checked address, keeping the host name for the Host header and TLS (SNI
    and the certificate check). Returns the status; the response body is never read."""
    url = checked.url.copy_with(host=checked.address)
    extensions = {"sni_hostname": checked.url.host} if checked.url.scheme == "https" else {}
    host = checked.url.netloc.decode("ascii")
    with (
        new_client() as client,
        client.stream(
            "POST",
            url,
            content=body,
            headers={**headers, "Host": host},
            extensions=extensions,
        ) as response,
    ):
        return response.status_code


def _record(session: Session, row: Webhook, status: int | None, error: str | None) -> None:
    now = datetime.now(UTC)
    row.last_attempt_at, row.last_status, row.last_error = now, status, error
    if error is None:
        row.last_success_at = now
    session.add(row)
    session.commit()


def deliver(
    session: Session,
    webhook_id: uuid.UUID,
    event: str,
    delivery_id: str,
    activity_id: uuid.UUID | None = None,
    now: Callable[[], float] = time.time,
) -> str:
    """Send one event to one webhook. Returns "sent", or why nothing was sent ("gone": the
    webhook, its user or the activity was deleted; "inactive": the user is deactivated).
    Raises DeliveryError if it was sent and failed, so the job is retried."""
    row = session.get(Webhook, webhook_id)
    if row is None:
        return "gone"
    user = session.get(User, row.user_id)
    if user is None:
        return "gone"
    if not user.is_active:
        return "inactive"
    payload: dict[str, Any] = {
        "id": delivery_id,
        "event": event,
        "created_at": datetime.now(UTC).isoformat(),
        "webhook_id": str(row.id),
    }
    if activity_id is not None:
        activity = session.get(StravaActivity, activity_id)
        if activity is None or activity.user_id != row.user_id:
            return "gone"
        payload |= activity_data(session, activity)
    secret = decrypt(row.secret_enc)
    url = row.url
    session.commit()  # hold nothing open across the request
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"terminator/{get_version()}",
        "Terminator-Event": event,
        "Terminator-Delivery": delivery_id,
        "Terminator-Signature": signature(secret, int(now()), body),
    }
    status: int | None = None
    error: str | None
    try:
        status = _post(target(url), headers, body)
    except WebhookError as e:  # the host moved to a private address, or vanished
        error = str(e)
    except httpx.TimeoutException:
        error = f"No answer within {TIMEOUT_S:g} seconds."
    except httpx.HTTPError as e:  # its message holds the URL: keep only the kind
        error = f"Couldn't connect ({type(e).__name__})."
    else:
        if 200 <= status < 300:
            error = None
        elif 300 <= status < 400:
            error = f"Answered {status}, a redirect; webhooks don't follow them."
        else:
            error = f"Answered {status}."
    _record(session, row, status, error)
    log.info(
        "webhooks.delivered" if error is None else "webhooks.failed",
        webhook_id=str(webhook_id),
        webhook_event=event,
        delivery_id=delivery_id,
        status=status,
    )
    if error is not None:
        raise DeliveryError(error)
    return "sent"
