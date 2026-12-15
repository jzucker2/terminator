"""Devices: a phone app's login, and where its push notifications go.

A device is made when the app logs in (POST /auth/device-login), and that login's tokens carry
its id. Removing the device logs that phone out; "log out everywhere" removes them all.
Nothing sends notifications yet: this keeps the token (APNs) for when something does.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Column, DateTime, ForeignKey, String, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey
from app.models.user import TokenPair


class SampleKind(StrEnum):
    """What a sample notification is of (POST /devices/current/test-push's `kind`, #58): a run
    (its two notifications), a workout or yoga, from the user's newest activity of that sport."""

    run = "run"
    workout = "workout"
    yoga = "yoga"


class TestPush(SQLModel):
    """POST /devices/current/test-push: a test notification, or with `kind` a sample."""

    # A sample of a real activity's notifications (its buttons act on it), from your newest of
    # that sport; leave out for the plain test ("Notifications work").
    kind: SampleKind | None = None


class DevicePlatform(StrEnum):
    ios = "ios"


# The app's own id for its install (`client_id`), so a login retried after a lost answer, or a
# second login from the same install, gets the same device rather than another.
CLIENT_ID_MAX = 100


class Device(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "devices"
    __table_args__ = (UniqueConstraint("user_id", "client_id", name="uq_devices_client"),)

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    name: str = Field(max_length=100)  # e.g. "Ada's iPhone", from the app
    platform: DevicePlatform = Field(sa_type=String(20))
    app_version: str | None = Field(default=None, max_length=50)
    # The push service's address for this app install (an APNs device token), once the app
    # has one. Unique: a token that turns up on another device (a reinstall, someone else
    # logging in on the phone) moves there, so no one gets another person's notifications.
    push_token: str | None = Field(
        default=None, sa_column=Column(String(512), unique=True, nullable=True)
    )
    # APNs keeps development builds (sandbox) apart from App Store ones.
    push_sandbox: bool = False
    # The newest push payload version the app says it reads (PAYLOAD_VERSION in
    # services/push.py), if it says (opt in: None, unknown, is sent everything as before). A
    # phone that reads only an older one gets no notifications until the app is updated.
    push_payload_version: int | None = None
    # The app's id for this install, if it sent one (DeviceInfo.client_id).
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)
    # Last login or token refresh from it.
    last_seen_at: datetime = Field(sa_type=DateTime(timezone=True))


class DeviceInfo(SQLModel):
    """What the app says about itself when it logs in."""

    name: str = Field(min_length=1, max_length=100)
    platform: DevicePlatform
    app_version: str | None = Field(default=None, max_length=50)
    push_token: str | None = Field(default=None, min_length=1, max_length=512)
    push_sandbox: bool = False
    # The newest push payload version it reads; optional (left out: unknown, sent as before).
    push_payload_version: int | None = Field(default=None, ge=1, le=1000)
    # The app's own id for this install (a UUID it keeps), optional: a login that sends one the
    # user already has a device with gets that device back (updated with the rest of this), so
    # a retry after a lost answer doesn't make a second one.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)


class DeviceLogin(SQLModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=128)
    device: DeviceInfo


class DevicePair(SQLModel):
    """Logging in with a QR code's pairing code (docs: accounts.md), in place of a password."""

    code: str = Field(max_length=32)  # XXXX-XXXX-XXXX; case, spaces and dashes don't matter
    device: DeviceInfo


class DeviceTokens(TokenPair):
    """Login tokens tied to the device made for them."""

    device_id: uuid.UUID


class DeviceUpdate(SQLModel):
    """Changes from the app: leave a field out to keep it. `push_token: null` stops pushes."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    app_version: str | None = Field(default=None, max_length=50)
    push_token: str | None = Field(default=None, min_length=1, max_length=512)
    push_sandbox: bool | None = None
    # The newest push payload version it reads (after an app update); null: unknown.
    push_payload_version: int | None = Field(default=None, ge=1, le=1000)


class DevicePublic(SQLModel):
    id: uuid.UUID
    name: str
    platform: DevicePlatform
    app_version: str | None
    has_push_token: bool  # the token itself is never shown
    push_sandbox: bool
    push_payload_version: int | None  # the newest push payload version it reads, if it said
    client_id: str | None = None  # the app's id for its install, if it sent one
    created_at: datetime
    last_seen_at: datetime
    current: bool  # the device this request's login belongs to
