"""Devices: a phone app's login, and where its push notifications go.

A device is made when the app logs in (POST /auth/device-login), and that login's tokens carry
its id. Removing the device logs that phone out; "log out everywhere" removes them all.
Nothing sends notifications yet: this keeps the token (APNs) for when something does.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey
from app.models.user import TokenPair


class DevicePlatform(StrEnum):
    ios = "ios"


class Device(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "devices"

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
    # Last login or token refresh from it.
    last_seen_at: datetime = Field(sa_type=DateTime(timezone=True))


class DeviceInfo(SQLModel):
    """What the app says about itself when it logs in."""

    name: str = Field(min_length=1, max_length=100)
    platform: DevicePlatform
    app_version: str | None = Field(default=None, max_length=50)
    push_token: str | None = Field(default=None, min_length=1, max_length=512)
    push_sandbox: bool = False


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


class DevicePublic(SQLModel):
    id: uuid.UUID
    name: str
    platform: DevicePlatform
    app_version: str | None
    has_push_token: bool  # the token itself is never shown
    push_sandbox: bool
    created_at: datetime
    last_seen_at: datetime
    current: bool  # the device this request's login belongs to
