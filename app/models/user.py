import uuid

from pydantic import EmailStr
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey


class UserBase(SQLModel):
    email: EmailStr = Field(unique=True, index=True, max_length=320)
    full_name: str | None = Field(default=None, max_length=255)


class User(UserBase, UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "users"

    hashed_password: str
    is_active: bool = True
    is_superuser: bool = False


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
