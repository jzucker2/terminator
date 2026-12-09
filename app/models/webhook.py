"""Outbound webhooks: URLs a user sets, which get a signed POST for each of their new
activities (app/services/webhooks.py)."""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

URL_MAX = 2000


class Webhook(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "webhooks"

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    url: str = Field(max_length=URL_MAX)
    description: str | None = Field(default=None, max_length=100)
    # Signs every request (HMAC-SHA256). Fernet-encrypted: it's needed again to sign, so it
    # can't be a hash. Shown to the user once, when the webhook is created.
    secret_enc: str
    # The last delivery attempt (retries included), for the user to see what's happening.
    last_attempt_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    last_status: int | None = None  # the HTTP status it answered; None: no answer
    last_error: str | None = Field(default=None, max_length=300)  # None if it succeeded
    last_success_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class WebhookCreate(SQLModel):
    url: str = Field(min_length=1, max_length=URL_MAX)  # http or https, on a public address
    description: str | None = Field(default=None, max_length=100)


class WebhookPublic(SQLModel):
    id: uuid.UUID
    url: str
    description: str | None
    created_at: datetime
    last_attempt_at: datetime | None
    last_status: int | None
    last_error: str | None
    last_success_at: datetime | None


class WebhookCreated(WebhookPublic):
    secret: str  # shown only in this response; store it now to check signatures
