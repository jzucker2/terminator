from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import tzinfo
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import OAuth2PasswordBearer
from redis import Redis
from rq import Queue
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.db import get_async_session
from app.core.security import InvalidTokenError, decode_claims
from app.models import ApiKey, Device, User
from app.models.api_key import ApiKeyScope
from app.services import api_keys, devices
from app.worker.queue import get_queue, get_redis

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{get_settings().api_v1_prefix}/auth/login")

SessionDep = Annotated[AsyncSession, Depends(get_async_session)]
TokenDep = Annotated[str, Depends(oauth2_scheme)]
QueueDep = Annotated[Queue, Depends(get_queue)]
RedisDep = Annotated[Redis, Depends(get_redis)]


def client_ip(request: Request) -> str:
    """The client's address, for rate limits. Behind a reverse proxy this is the proxy's,
    unless uvicorn trusts it: set FORWARDED_ALLOW_IPS to the proxy's address."""
    return request.client.host if request.client else "unknown"


CREDENTIALS_ERROR = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
    headers={"WWW-Authenticate": "Bearer"},
)


@dataclass(frozen=True)
class Login:
    """Who a request's access token logs in, and the phone app device it belongs to, if any."""

    user: User
    device: Device | None


async def get_current_login(session: SessionDep, token: TokenDep) -> Login:
    try:
        claims = decode_claims(token, "access")
    except InvalidTokenError:
        raise CREDENTIALS_ERROR from None
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active or not claims.current_for(user.session_epoch):
        raise CREDENTIALS_ERROR
    device = None
    if claims.device_id is not None:
        # A device's login lasts only as long as the device: removing it logs the phone out.
        device = await devices.get(session, user.id, claims.device_id)
        if device is None:
            raise CREDENTIALS_ERROR
    return Login(user, device)


CurrentLogin = Annotated[Login, Depends(get_current_login)]


async def get_current_user(login: CurrentLogin) -> User:
    return login.user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_current_superuser(user: CurrentUser) -> User:
    if not user.is_superuser:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Requires a superuser")
    return user


SuperUser = Annotated[User, Depends(get_current_superuser)]


def get_time_zone(
    tz: Annotated[
        str | None,
        Query(
            max_length=64,
            description="Your time zone (IANA, e.g. America/New_York), for what's today and "
            "which day each activity falls on; without it, your time_zone preference, or the "
            "server's TIMEZONE.",
        ),
    ] = None,
) -> tzinfo | None:
    """The `tz` query parameter as a time zone, or None without one (callers then use the
    user's time zone, or the server's TIMEZONE). 422 for one the server doesn't know."""
    if not tz:
        return None
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown time zone") from None


# A route's dates in the caller's time zone (`?tz=`), as GET /home and GET /rotation take it.
TimeZoneDep = Annotated[tzinfo | None, Depends(get_time_zone)]


def require_api_key(scope: ApiKeyScope) -> Callable[..., Awaitable[ApiKey]]:
    """A dependency that accepts only an API key with `scope` (as `Authorization: Bearer`).
    Login tokens aren't accepted, even a superuser's."""

    async def dependency(request: Request, session: SessionDep) -> ApiKey:
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not key:
            raise CREDENTIALS_ERROR
        row = await api_keys.authenticate(session, key.strip(), scope)
        if row is None:
            raise CREDENTIALS_ERROR
        return row

    return dependency


def login_or_api_key(scope: ApiKeyScope) -> Callable[..., Awaitable[User]]:
    """A dependency for routes a machine may call on its owner's behalf: the user logged in
    by an access token, or the owner of an API key with `scope` (a key is told apart by its
    `tk_` start). The key stands in for its owner only on routes that use this."""

    # The bearer token comes through oauth2_scheme, so /docs shows the route as needing it.
    async def dependency(session: SessionDep, token: TokenDep) -> User:
        token = token.strip()
        if api_keys.split_key(token) is None:
            return (await get_current_login(session, token)).user
        row = await api_keys.authenticate(session, token, scope)
        user = await session.get(User, row.user_id) if row is not None else None
        if user is None:
            raise CREDENTIALS_ERROR
        return user

    return dependency
