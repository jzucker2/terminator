import uuid
from enum import StrEnum
from typing import Any

from pydantic import EmailStr
from sqlalchemy import Column, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey


class WeekStart(StrEnum):
    monday = "monday"
    sunday = "sunday"

    @property
    def weekday(self) -> int:
        """As date.weekday() numbers it: Monday 0 ... Sunday 6."""
        return 6 if self is WeekStart.sunday else 0


class UserBase(SQLModel):
    email: EmailStr = Field(unique=True, index=True, max_length=320)
    full_name: str | None = Field(default=None, max_length=255)


class User(UserBase, UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "users"

    hashed_password: str
    is_active: bool = True
    is_superuser: bool = False
    # First day of the week on the GUI's home page.
    week_start: WeekStart = Field(
        default=WeekStart.monday,
        sa_column=Column(String(10), nullable=False, server_default=WeekStart.monday.value),
    )
    # Quick names for renaming activities, by Strava sport type (see services/presets.py).
    # None until the user edits them: until then they get DEFAULT_PRESETS.
    name_presets: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )


class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)


class UserPublic(UserBase):
    id: uuid.UUID
    is_active: bool


class TokenPair(SQLModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105


class RefreshRequest(SQLModel):
    refresh_token: str


class NamePresets(SQLModel):
    """Quick names for renaming activities, by Strava sport type."""

    presets: dict[str, list[str]]
    defaults: bool  # true until the user edits them


class NamePresetsUpdate(SQLModel):
    # One sport type's names, in order. Blank and repeated names are dropped; none removes
    # the sport type.
    names: list[str]
