"""Invites: one-time codes that let someone sign up while sign-ups are by invite."""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

# A client's own id for an invite it makes (`client_id`), so a retry finds it.
CLIENT_ID_MAX = 100


class Invite(UUIDPrimaryKey, Timestamps, table=True):
    """Only the code's SHA-256 hash is stored; the code is shown once, when it's made (and to a
    retry of that request, for SHOWN_AGAIN_FOR: users.create_invite)."""

    __tablename__ = "invites"
    __table_args__ = (UniqueConstraint("created_by", "client_id", name="uq_invites_client"),)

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
    # The id a client gave it when making it (`client_id`), so a retry of that request finds
    # it rather than making another; unique per superuser who made it.
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)


class InviteCreate(SQLModel):
    note: str | None = Field(default=None, max_length=200)
    expires_in_days: int = Field(default=7, ge=1, le=90)
    # The client's own id for this invite: sent again (a retry whose answer was lost), the
    # invite it made comes back, with its code for 10 minutes, rather than a new one.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)


class InvitePublic(SQLModel):
    id: uuid.UUID
    note: str | None
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None
    used_by_email: str | None = None
    client_id: str | None = None  # as it was made with, if it was


class InviteCreated(InvitePublic):
    code: str  # shown only in this response
    # The code as a link that opens the phone app's sign-up with this server and the code
    # filled in (terminator://signup?v=1&server=...&code=...), also shown only here.
    link: str
