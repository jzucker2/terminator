"""Invites: one-time codes that let someone sign up while sign-ups are by invite."""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey


class Invite(UUIDPrimaryKey, Timestamps, table=True):
    """Only the code's SHA-256 hash is stored; the code is shown once, when it's made."""

    __tablename__ = "invites"

    code_hash: str = Field(unique=True, index=True, max_length=64)
    note: str | None = Field(default=None, max_length=200)  # who it's for
    created_by: uuid.UUID | None = Field(
        default=None, sa_column=Column(ForeignKey("users.id", ondelete="SET NULL"))
    )
    expires_at: datetime = Field(sa_type=DateTime(timezone=True))
    used_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    used_by: uuid.UUID | None = Field(
        default=None, sa_column=Column(ForeignKey("users.id", ondelete="SET NULL"))
    )


class InviteCreate(SQLModel):
    note: str | None = Field(default=None, max_length=200)
    expires_in_days: int = Field(default=7, ge=1, le=90)


class InvitePublic(SQLModel):
    id: uuid.UUID
    note: str | None
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None
    used_by_email: str | None = None


class InviteCreated(InvitePublic):
    code: str  # shown only in this response
    # The code as a link that opens the phone app's sign-up with this server and the code
    # filled in (terminator://signup?v=1&server=...&code=...), also shown only here.
    link: str
