"""API keys for machines (e.g. Prometheus). Superusers only."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import RedisDep, SessionDep, SuperUser
from app.models.api_key import ApiKeyCreate, ApiKeyCreated, ApiKeyPublic
from app.services import api_keys
from app.services.api_keys import ApiKeyError, KeyShownAlready

router = APIRouter(prefix="/api-keys", tags=["api-keys"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Made before, with this `client_id`: that key"},
        409: {"description": "Made with this `client_id` over 10 minutes ago: not shown again"},
    },
)
async def create_api_key(
    body: ApiKeyCreate, session: SessionDep, redis: RedisDep, user: SuperUser, response: Response
) -> ApiKeyCreated:
    """Create a key owned by you. The response is the only time the key is shown.
    With a `client_id` you made one with already (a retry whose answer was lost), that key is
    returned with 200 if it was made in the last 10 minutes, and nothing is made, whatever the
    rest says. Later, 409: it exists, and isn't shown again (revoke it and make another)."""
    try:
        public, key, new = await api_keys.create(
            session,
            redis,
            user,
            body.name,
            body.scopes,
            body.expires_in_days,
            client_id=body.client_id,
        )
    except ApiKeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    except KeyShownAlready:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A key was made with this client_id over 10 minutes ago, and it isn't shown again: "
            "revoke it and make another if you need the key.",
        ) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return ApiKeyCreated(**public.model_dump(), key=key)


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
    return await api_keys.list_keys(session, name=name, include_revoked=include_revoked)


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: uuid.UUID, session: SessionDep, user: SuperUser) -> None:
    """Revoke a key. It stops working at once; the row is kept so listings show it."""
    if not await api_keys.revoke(session, key_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
