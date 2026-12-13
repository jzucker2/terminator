import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey


class ApiKeyScope(StrEnum):
    """What a key may do. Keys work only where a route asks for one of their scopes; they
    never stand in for a user's login, except that an `apple_health` key sends samples as its
    owner (`POST /apple-health/samples`, and nothing else)."""

    metrics = "metrics"  # scrape GET /metrics
    # send Apple Health samples (POST /apple-health/samples) as its owner; nothing else
    apple_health = "apple_health"


# Scopes only a superuser's key may hold. A key with one stops working if its owner stops
# being a superuser.
SUPERUSER_SCOPES = frozenset({ApiKeyScope.metrics})


class ApiKey(UUIDPrimaryKey, Timestamps, table=True):
    """A long-lived key for machines (e.g. Prometheus). Only its SHA-256 hash is stored."""

    __tablename__ = "api_keys"

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    name: str = Field(max_length=100)  # label, e.g. "prometheus"
    # The key's visible id (the part after "tk_"), used to look it up. Not secret.
    prefix: str = Field(unique=True, index=True, max_length=32)
    key_hash: str = Field(max_length=64)
    scopes: list[str] = Field(sa_column=Column(ARRAY(String), nullable=False))
    expires_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    last_used_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    revoked_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class ApiKeyCreate(SQLModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[ApiKeyScope] = Field(min_length=1)
    # None means the key doesn't expire.
    expires_in_days: int | None = Field(default=None, ge=1)


class ApiKeyPublic(SQLModel):
    id: uuid.UUID
    user_id: uuid.UUID
    owner_email: str
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyPublic):
    key: str  # shown only in this response; store it now
