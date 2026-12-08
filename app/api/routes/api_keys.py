"""API keys for machines (e.g. Prometheus). Superusers only."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlmodel import col, select

from app.api.deps import SessionDep, SuperUser
from app.models import ApiKey, User
from app.models.api_key import ApiKeyCreate, ApiKeyCreated, ApiKeyPublic
from app.services.api_keys import ApiKeyError, new_api_key

router = APIRouter(prefix="/api-keys", tags=["api-keys"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_api_key(body: ApiKeyCreate, session: SessionDep, user: SuperUser) -> ApiKeyCreated:
    """Create a key owned by you. The response is the only time the key is shown."""
    try:
        row, key = new_api_key(user, body.name, body.scopes, body.expires_in_days)
    except ApiKeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return ApiKeyCreated.model_validate(row, update={"key": key, "owner_email": user.email})


@router.get("")
async def list_api_keys(
    session: SessionDep,
    user: SuperUser,
    name: Annotated[
        str | None,
        Query(min_length=1, description="Only keys whose name contains this (any case)"),
    ] = None,
    include_revoked: bool = False,
) -> list[ApiKeyPublic]:
    """Every user's keys, newest first, with each owner's email. Keys themselves are never
    shown again."""
    query = (
        select(ApiKey, User.email)
        .join(User, col(User.id) == col(ApiKey.user_id))
        .order_by(col(ApiKey.created_at).desc())
    )
    if not include_revoked:
        query = query.where(col(ApiKey.revoked_at).is_(None))
    if name is not None:
        # Escape LIKE's wildcards so "_" and "%" in the filter match themselves.
        pattern = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(col(ApiKey.name).ilike(f"%{pattern}%", escape="\\"))
    return [
        ApiKeyPublic.model_validate(key, update={"owner_email": email})
        for key, email in await session.exec(query)
    ]


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: uuid.UUID, session: SessionDep, user: SuperUser) -> None:
    """Revoke a key. It stops working at once; the row is kept so listings show it."""
    row = await session.get(ApiKey, key_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        session.add(row)
        await session.commit()
