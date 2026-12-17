"""Devices (phone app logins, with push tokens), shared by the API and the GUI."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, update
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Device, User
from app.models.device import DeviceInfo, DevicePlatform, DevicePublic


async def _release(session: AsyncSession, push_token: str, keep: uuid.UUID | None) -> None:
    """Take `push_token` off any other device: it now reaches this one (see Device).

    Takes a transaction-scoped lock on the token first, so two logins claiming it at once
    take turns instead of one hitting the unique constraint: the later one waits for the
    earlier to commit, then takes the token from it (the device that sent it last wins).
    """
    await session.exec(select(func.pg_advisory_xact_lock(func.hashtext(push_token))))
    await session.exec(
        update(Device)
        .where(col(Device.push_token) == push_token, col(Device.id) != keep)
        .values(push_token=None)
    )


async def lock_client(session: AsyncSession, client_id: str) -> None:
    """Take a transaction-scoped lock on an install's `client_id` (held until commit), so logins
    from it take turns: the later one finds the earlier's device rather than hitting the unique
    constraint, and a pairing retry waits for the first use to store its device. Taking it again
    in the same transaction is fine."""
    key = f"device:{client_id}"
    await session.exec(select(func.pg_advisory_xact_lock(func.hashtext(key))))


async def _by_client_id(session: AsyncSession, user_id: uuid.UUID, client_id: str) -> Device | None:
    """The user's device with this `client_id`, under its lock (`lock_client`)."""
    await lock_client(session, client_id)
    query = select(Device).where(Device.user_id == user_id, Device.client_id == client_id)
    return (await session.exec(query)).first()


async def has_client(session: AsyncSession, user_id: uuid.UUID, client_id: str) -> bool:
    """Whether the user has a device with this `client_id` (a pairing retry's, still there)."""
    return await _by_client_id(session, user_id, client_id) is not None


async def register(session: AsyncSession, user: User, info: DeviceInfo) -> Device:
    """A device for this login: a new one, or with a `client_id` the user already has a device
    with, that one (its old logins keep working), updated with only the fields this request
    sends: one left out keeps its value (a push token set since with PATCH /devices/current,
    say), an explicit null clears it."""
    now = datetime.now(UTC)
    found = await _by_client_id(session, user.id, info.client_id) if info.client_id else None
    if found is not None:
        device = found
        for field, value in info.model_dump(exclude_unset=True).items():
            setattr(device, field, value)
        device.last_seen_at = now
    else:
        device = Device(id=uuid.uuid4(), user_id=user.id, last_seen_at=now, **info.model_dump())
    if info.push_token:
        await _release(session, info.push_token, device.id)
    session.add(device)
    await session.commit()
    await session.refresh(device)
    return device


async def update_device(session: AsyncSession, device: Device, changes: dict[str, Any]) -> None:
    """Apply the fields the app sent (DeviceUpdate, unset ones left out)."""
    if changes.get("push_token"):
        await _release(session, changes["push_token"], device.id)
    for field, value in changes.items():
        setattr(device, field, value)
    session.add(device)
    await session.commit()
    await session.refresh(device)


async def touch(session: AsyncSession, device: Device) -> None:
    device.last_seen_at = datetime.now(UTC)
    session.add(device)
    await session.commit()


async def get(session: AsyncSession, user_id: uuid.UUID, device_id: uuid.UUID) -> Device | None:
    device = await session.get(Device, device_id)
    return device if device is not None and device.user_id == user_id else None


async def list_devices(session: AsyncSession, user_id: uuid.UUID) -> list[Device]:
    query = (
        select(Device).where(Device.user_id == user_id).order_by(col(Device.last_seen_at).desc())
    )
    return list(await session.exec(query))


async def reachable(
    session: AsyncSession, device_id: uuid.UUID | None = None
) -> list[tuple[Device, str]]:
    """Every device that can get notifications (a push token, an active owner), with its
    owner's email, by email then name: for a superuser's test notification (Admin > Push
    notifications). Only the device `device_id`, if given."""
    query = (
        select(Device, User.email)
        .join(User, col(User.id) == col(Device.user_id))
        .where(col(Device.push_token).is_not(None), col(User.is_active))
        .order_by(col(User.email), col(Device.name))
    )
    if device_id is not None:
        query = query.where(col(Device.id) == device_id)
    return [(device, email) for device, email in await session.exec(query)]


async def without_token(session: AsyncSession) -> list[tuple[Device, str]]:
    """Devices of active owners with no push token (never had one, notifications off in the
    app, or dropped as Apple didn't know it), with their owner's email, by email then name: for
    Admin > Push notifications, which lists those whose token a test dropped, with its answer."""
    query = (
        select(Device, User.email)
        .join(User, col(User.id) == col(Device.user_id))
        .where(col(Device.push_token).is_(None), col(User.is_active))
        .order_by(col(User.email), col(Device.name))
    )
    return [(device, email) for device, email in await session.exec(query)]


async def remove(session: AsyncSession, device: Device) -> None:
    """Log the device out: its tokens stop working, and its push token goes with it.

    Holds the user's row first, as a password change and log out everywhere do (so they never
    lock in opposite orders), so a removal can't slip in while a password change checks the
    phone it keeps. One already gone (logged out everywhere meanwhile) is nothing to do."""
    await session.exec(select(User.id).where(col(User.id) == device.user_id).with_for_update())
    await session.exec(delete(Device).where(col(Device.id) == device.id))
    await session.commit()


def public(device: Device, current: uuid.UUID | None = None) -> DevicePublic:
    return DevicePublic(
        **device.model_dump(exclude={"push_token", "platform"}),
        platform=DevicePlatform(device.platform),  # the database gives back a plain str
        has_push_token=device.push_token is not None,
        current=device.id == current,
    )
