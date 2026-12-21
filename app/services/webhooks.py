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

The body carries `version` (PAYLOAD_VERSION). A 2xx answer is success. Anything else (no answer
within TIMEOUT_S, a redirect, which is never followed, or any other status) fails the job,
which is retried (followups.WEBHOOK_RETRY). After PAUSE_AFTER deliveries in a row fail on
their last attempt, the webhook is paused until its owner resumes it.

Webhooks may not reach private addresses (WEBHOOKS_ALLOW_PRIVATE turns that off): the host is
checked when a webhook is added and again for each delivery, and the request goes to the very
address that was checked (with the host name kept for TLS and the Host header), so a DNS
answer that changes in between can't redirect it. Public addresses need https; plain http
stays on a private network. Never log a webhook's URL: some carry a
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
from rq.timeouts import JobTimeoutException
from sqlmodel import Session, col, func, select, update
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.security import SHOWN_AGAIN_FOR, decrypt, encrypt
from app.core.version import get_version
from app.models import ActivityAirQuality, ActivityWeather, StravaActivity, User, Webhook
from app.models.conditions import ActivityConditions, AirQualityPublic, WeatherPublic
from app.models.strava import ActivityPublic
from app.models.webhook import WebhookPublic
from app.services import locks, server_settings
from app.services.conditions import ordered as conditions_order

log = structlog.get_logger(__name__)

MAX_PER_USER = 10
TIMEOUT_S = 10.0  # httpx's, for each connect and each read
# The most a delivery may take in all (its job's RQ timeout, followups.queue_webhook): a
# receiver can't keep the worker by answering a byte every few seconds, each read inside
# TIMEOUT_S. Room for 3 addresses' connect timeouts and an answer.
DELIVERY_LIMIT_S = 60
SECRET_PREFIX = "whsec_"  # noqa: S105 (a label, not a secret)
ACTIVITY_CREATED = "activity.created"
PING = "ping"
# The payload's shape. Bump it for a change that could break a receiver (a field removed,
# renamed or retyped); adding a field doesn't need it.
PAYLOAD_VERSION = 1
# A webhook is paused after this many deliveries in a row failed every attempt (about 7
# hours each, retries included), so a receiver that's gone for good stops getting tries.
PAUSE_AFTER = 3
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")  # deprecated ::a.b.c.d
MAX_ADDRESSES = 3  # tried in turn when one can't be reached (an IPv6 one without IPv6, say)


class SecretShownAlready(Exception):  # noqa: N818 (not an error in the request, a 409)
    """A retry (the same `client_id`) of an add more than SHOWN_AGAIN_FOR ago: the webhook
    exists, and its secret isn't shown again."""


class WebhookError(ValueError):
    """A webhook can't be added as asked (a bad or private URL, too many). The message is for
    the user."""


class DeliveryError(Exception):
    """A delivery failed. The message never holds the URL."""


# --- Addresses -------------------------------------------------------------------------


def _public(address: str) -> bool:
    """Whether an IP address is on the public internet. IPv6 forms that carry an IPv4
    address (mapped, compatible, NAT64, 6to4, Teredo) are judged by it."""
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64 or (ip in _V4_COMPATIBLE and int(ip) > 1):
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
    addresses: list[str]  # the IPs to connect to, checked, in the order DNS gave them

    @property
    def host(self) -> str:
        """The host name in ASCII (an international one as punycode), for TLS."""
        return self.url.raw_host.decode("ascii")


def target(url: str) -> Target:
    """Check a webhook URL and pick the addresses to send to. Raises WebhookError (with a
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
        addresses = resolve(parsed.raw_host.decode("ascii"), port)
    except (OSError, UnicodeError):
        raise WebhookError("Couldn't find that host.") from None
    if not addresses:
        raise WebhookError("Couldn't find that host.")
    if not get_settings().webhooks_allow_private and not all(map(_public, addresses)):
        raise WebhookError(
            "That host is on a private network (or this server). Webhooks can only go to "
            "public addresses."
        )
    # Across the internet the activity (start location included) goes encrypted. Plain http
    # only stays on a private network, which needs WEBHOOKS_ALLOW_PRIVATE.
    if parsed.scheme == "http" and any(map(_public, addresses)):
        raise WebhookError("Webhooks to public addresses must use https://.")
    return Target(parsed, addresses[:MAX_ADDRESSES])


# --- The switch for everyone (server_settings) -----------------------------------------


def enabled(session: Session) -> bool:
    """Whether a superuser left webhooks on for everyone (the default)."""
    return bool(server_settings.read(session, server_settings.WEBHOOKS)[server_settings.WEBHOOKS])


async def aenabled(session: AsyncSession) -> bool:
    found = await server_settings.aread(session, server_settings.WEBHOOKS)
    return bool(found[server_settings.WEBHOOKS])


async def set_enabled(session: AsyncSession, by: uuid.UUID, on: bool) -> bool:
    """Turn deliveries on or off for everyone. Off, new activities queue none, and those
    already queued (tests too) are skipped when they run; users keep their webhooks."""
    await server_settings.write(session, by, {server_settings.WEBHOOKS: on})
    log.info("webhooks.switch_set", by=str(by), enabled=on)
    return on


# --- Managing webhooks (async, for routes) ---------------------------------------------


def _public_view(row: Webhook) -> WebhookPublic:
    return WebhookPublic.model_validate(row)


async def list_webhooks(session: AsyncSession, user_id: uuid.UUID) -> list[WebhookPublic]:
    rows = await session.exec(
        select(Webhook).where(Webhook.user_id == user_id).order_by(col(Webhook.created_at))
    )
    return [_public_view(r) for r in rows]


async def _by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str | None
) -> Webhook | None:
    if client_id is None:
        return None
    query = select(Webhook).where(Webhook.user_id == user_id, Webhook.client_id == client_id)
    return (await session.exec(query)).first()


def _again(row: Webhook) -> tuple[Webhook, str, bool]:
    """A webhook added before with this `client_id`, for a retry: with its secret while it's
    fresh, else SecretShownAlready."""
    if datetime.now(UTC) - row.created_at > SHOWN_AGAIN_FOR:
        raise SecretShownAlready
    return row, decrypt(row.secret_enc), False


async def create(
    session: AsyncSession,
    user_id: uuid.UUID,
    url: str,
    description: str | None,
    client_id: str | None = None,
) -> tuple[Webhook, str, bool]:
    """Add a webhook. Returns the row (committed), its secret to show, and whether it's new.

    With a `client_id` the user added one with already (a retry whose answer was lost), that
    webhook is returned as it is, whatever the rest of the request says, with its secret if it
    was added within SHOWN_AGAIN_FOR; after that, SecretShownAlready. Raises WebhookError."""
    if found := await _by_client_id(session, user_id, client_id):
        return _again(found)
    checked = await run_in_threadpool(target, url)  # DNS: off the event loop, before any lock
    # Count and add holding the user's row, so adds at the same moment go one at a time and
    # can't each see room under the cap. The commit below releases it.
    await locks.hold_user(session, user_id)  # never FOR UPDATE: a phone logging in waits on it
    # A copy of this request sent at the same moment may have added it while this one waited
    # for the lock: a retry gets that one, never a second (or a refusal at the cap).
    if found := await _by_client_id(session, user_id, client_id):
        await session.commit()  # release the lock (a rollback would expire the caller's objects)
        return _again(found)
    count = (await session.exec(select(func.count()).where(col(Webhook.user_id) == user_id))).one()
    if count >= MAX_PER_USER:
        # Release the lock with a commit (nothing was written): a rollback would expire the
        # objects the caller loaded, such as the user its page still needs.
        await session.commit()
        raise WebhookError(f"You can have up to {MAX_PER_USER} webhooks.")
    secret = SECRET_PREFIX + secrets.token_urlsafe(32)
    row = Webhook(
        user_id=user_id,
        url=str(checked.url),
        description=(description or "").strip() or None,
        secret_enc=encrypt(secret),
        client_id=client_id,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    log.info("webhooks.created", user_id=str(user_id), webhook_id=str(row.id))
    return row, secret, True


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


async def resume(session: AsyncSession, user_id: uuid.UUID, webhook_id: uuid.UUID) -> bool:
    """Unpause one of the user's webhooks (and forget its failures). Deliveries for activities
    that arrived while it was paused aren't sent."""
    row = await get(session, user_id, webhook_id)
    if row is None:
        return False
    row.paused_at, row.failed_deliveries = None, 0
    session.add(row)
    await session.commit()
    log.info("webhooks.resumed", user_id=str(user_id), webhook_id=str(webhook_id))
    return True


def ids_for(session: Session, user_id: uuid.UUID) -> list[uuid.UUID]:
    """The user's webhooks that new activities go to (not paused ones)."""
    return list(
        session.exec(
            select(Webhook.id).where(Webhook.user_id == user_id, col(Webhook.paused_at).is_(None))
        )
    )


# --- Delivery (sync, for jobs) ---------------------------------------------------------


def activity_data(session: Session, activity: StravaActivity) -> dict[str, Any]:
    """The activity as GET /activities lists it (SI units), with its weather and air quality
    as GET /activities/{id}/conditions gives them (`weather` and `air_quality`, null if none;
    every source's in `weather_sources` and `air_quality_sources`)."""
    weather = session.exec(
        select(ActivityWeather).where(ActivityWeather.activity_id == activity.id)
    ).all()
    air = session.exec(
        select(ActivityAirQuality).where(ActivityAirQuality.activity_id == activity.id)
    ).all()
    found = ActivityConditions.of(
        [WeatherPublic.model_validate(w) for w in conditions_order(weather)],
        [AirQualityPublic.model_validate(a) for a in conditions_order(air)],
    ).model_dump(mode="json")
    return {
        # `missing` is the API's (worked out per request), never sent on; the summary too
        # (the full readings are below).
        "activity": ActivityPublic.model_validate(activity).model_dump(
            mode="json", exclude={"missing", "conditions_summary"}
        ),
        **found,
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
    """POST to a checked address, keeping the host name for the Host header and TLS (SNI and
    the certificate check). Tries the next address only if one can't be connected to (never
    after a request was sent, so it's never sent twice). Returns the status; the response body
    is never read."""
    extensions = {"sni_hostname": checked.host} if checked.url.scheme == "https" else {}
    host = checked.url.netloc.decode("ascii")
    for i, address in enumerate(checked.addresses):
        try:
            with (
                new_client() as client,
                client.stream(
                    "POST",
                    checked.url.copy_with(host=address),
                    content=body,
                    headers={**headers, "Host": host},
                    extensions=extensions,
                ) as response,
            ):
                return response.status_code
        except (httpx.ConnectError, httpx.ConnectTimeout):  # nothing was sent
            if i == len(checked.addresses) - 1:
                raise
    raise AssertionError("target() always gives an address")


def _record(
    session: Session,
    webhook_id: uuid.UUID,
    status: int | None,
    error: str | None,
    counts: bool = False,
) -> None:
    """Note how the attempt went: UPDATEs, so a webhook removed meanwhile is just skipped. A
    success resets the failures in a row; a failure that `counts` (a delivery's last attempt,
    not a test) adds one, and pauses the webhook at PAUSE_AFTER."""
    now = datetime.now(UTC)
    values: dict[str, Any] = {"last_attempt_at": now, "last_status": status, "last_error": error}
    if error is None:
        values |= {"last_success_at": now, "failed_deliveries": 0}
    elif counts:
        values["failed_deliveries"] = col(Webhook.failed_deliveries) + 1
    by_id = col(Webhook.id) == webhook_id
    session.exec(update(Webhook).where(by_id).values(**values))
    if error is not None and counts:
        paused = session.exec(
            update(Webhook)
            .where(
                by_id,
                col(Webhook.failed_deliveries) >= PAUSE_AFTER,
                col(Webhook.paused_at).is_(None),
            )
            .values(paused_at=now)
            .returning(col(Webhook.id))
        ).first()
        if paused is not None:
            log.warning("webhooks.paused", webhook_id=str(webhook_id), after=PAUSE_AFTER)
    session.commit()


def deliver(
    session: Session,
    webhook_id: uuid.UUID,
    event: str,
    delivery_id: str,
    activity_id: uuid.UUID | None = None,
    now: Callable[[], float] = time.time,
    last_attempt: bool = True,
) -> str:
    """Send one event to one webhook. Returns "sent", or why nothing was sent ("gone": the
    webhook, its user or the activity was deleted; "inactive": the user is deactivated;
    "off": a superuser turned webhooks off for everyone; "paused"). Raises DeliveryError if it
    was sent and failed, so the job is retried.
    `last_attempt`: no retries are left, so a failure counts towards pausing the webhook."""
    row = session.get(Webhook, webhook_id)
    if row is None:
        return "gone"
    user = session.get(User, row.user_id)
    if user is None:
        return "gone"
    if not user.is_active:
        return "inactive"
    if not enabled(session):  # a superuser turned webhooks off for everyone
        return "off"
    if row.paused_at is not None and event != PING:  # queued before it was paused
        return "paused"
    payload: dict[str, Any] = {
        "version": PAYLOAD_VERSION,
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
    except JobTimeoutException:  # RQ's alarm, at DELIVERY_LIMIT_S: record it, then fail
        error = f"No complete answer within {DELIVERY_LIMIT_S} seconds."
    except httpx.TimeoutException:
        error = f"No answer within {TIMEOUT_S:g} seconds."
    except httpx.ConnectError as e:  # its message can hold the URL: keep only the kind
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            error = "Its TLS certificate isn't valid (expired, self-signed, or for another host)."
        else:
            error = "Couldn't connect (ConnectError)."
    except httpx.HTTPError as e:
        error = f"Couldn't connect ({type(e).__name__})."
    else:
        if 200 <= status < 300:
            error = None
        elif 300 <= status < 400:
            error = f"Answered {status}, a redirect; webhooks don't follow them."
        else:
            error = f"Answered {status}."
    _record(session, webhook_id, status, error, counts=last_attempt and event != PING)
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


async def webhook_counts(session: AsyncSession) -> dict[str, int]:
    """For the webhooks gauge: users' webhooks, active or paused (after PAUSE_AFTER failed
    deliveries in a row, until their owner resumes them)."""
    paused = col(Webhook.paused_at).is_not(None)
    row = (
        await session.exec(select(func.count().filter(~paused), func.count().filter(paused)))
    ).one()
    return {"active": row[0], "paused": row[1]}
