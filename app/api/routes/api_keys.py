"""API keys for machines (e.g. Prometheus). Superusers only."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status
from sqlmodel import col, select

from app.api.deps import SessionDep, SuperUser
from app.models import ApiKey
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
    return ApiKeyCreated.model_validate(row, update={"key": key})


@router.get("", response_model=list[ApiKeyPublic])
async def list_api_keys(
    session: SessionDep, user: SuperUser, include_revoked: bool = False
) -> list[ApiKey]:
    """Every user's keys, newest first. Keys themselves are never shown again."""
    query = select(ApiKey).order_by(col(ApiKey.created_at).desc())
    if not include_revoked:
        query = query.where(col(ApiKey.revoked_at).is_(None))
    return list(await session.exec(query))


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
