import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlmodel import select
from starlette.concurrency import run_in_threadpool

from app.api.deps import CREDENTIALS_ERROR, CurrentUser, RedisDep, SessionDep, client_ip
from app.core import auth_events
from app.core.security import (
    InvalidTokenError,
    create_access_token,
    create_refresh_token,
    decode_claims,
    verify_password,
)
from app.models import User
from app.models.device import DeviceLogin, DevicePair, DeviceTokens
from app.models.user import RefreshRequest, Signups, TokenPair, UserPublic, UserRegister
from app.services import devices, pairing, rate_limit, users

router = APIRouter(prefix="/auth", tags=["auth"])

SIGNUP_STATUS = {"closed": 403, "invite": 403, "taken": 409}


def _tokens(user: User, device: uuid.UUID | None = None) -> TokenPair:
    return TokenPair(
        access_token=create_access_token(user.id, user.session_epoch, device),
        refresh_token=create_refresh_token(user.id, user.session_epoch, device),
    )


def too_many(wait: int, what: str) -> HTTPException:
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"Too many {what}; try again in {max(1, wait // 60)} minute(s)",
        headers={"Retry-After": str(wait)},
    )


@router.get("/signups")
async def signups(session: SessionDep) -> Signups:
    """Who may sign up here (Admin's choice, else SIGNUPS), for a sign-up screen to ask before
    showing itself: open (anyone), invite (needs `invite_code`) or closed (nobody). No login
    needed: the web app's sign-up page says as much to anyone."""
    mode, _ = await users.signups(session)
    return Signups(signups=mode)


@router.post("/register", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
async def register(
    body: UserRegister, request: Request, session: SessionDep, redis: RedisDep
) -> User:
    """Create an account, if sign-ups allow (`GET /auth/signups`: Admin's choice, else
    SIGNUPS): open (anyone), invite (needs `invite_code`) or closed (403). Limited per client
    IP (429)."""
    limits = [rate_limit.signup_limit(client_ip(request))]
    if wait := await run_in_threadpool(rate_limit.hit, redis, limits):
        auth_events.signup(request, "rate_limited")
        raise too_many(wait, "sign-ups from your address")
    try:
        user = await users.sign_up(
            session, body.email, body.password, body.full_name, body.invite_code
        )
    except users.SignupError as error:
        auth_events.signup(request, "rejected")
        raise HTTPException(SIGNUP_STATUS[error.kind], str(error)) from None
    auth_events.signup(request, "success")
    return user


async def check_login(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    email: str,
    password: str,
    via: auth_events.Via,
) -> User:
    """The user for these credentials, counting failures against the login limits. Shared
    with the GUI. Raises 401 (wrong), 403 (inactive) or 429 (too many failures)."""
    # Every attempt counts as a failure up front (so overlapping attempts can't all slip under
    # the cap); a correct password takes it back.
    limits = rate_limit.login_limits(email, client_ip(request))
    if wait := await run_in_threadpool(rate_limit.hit, redis, limits):
        auth_events.login(request, via, "rate_limited")
        raise too_many(wait, "failed logins")
    user = (
        await session.exec(select(User).where(User.email == rate_limit.normalize_email(email)))
    ).first()
    if user is None or not verify_password(password, user.hashed_password):
        auth_events.login(request, via, "failure")
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    await run_in_threadpool(rate_limit.refund, redis, limits[1:])  # this address's count
    await run_in_threadpool(rate_limit.clear, redis, limits[:1])  # this email's failures
    if not user.is_active:
        auth_events.login(request, via, "inactive")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Inactive user")
    auth_events.login(request, via, "success")
    return user


@router.post("/login")
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    request: Request,
    session: SessionDep,
    redis: RedisDep,
) -> TokenPair:
    """OAuth2 password flow: `username` is the email address. Repeated failures for an
    email or from an address are refused with 429 for a while."""
    user = await check_login(request, session, redis, form.username, form.password, "api")
    return _tokens(user)


@router.post("/device-login", status_code=status.HTTP_201_CREATED)
async def device_login(
    body: DeviceLogin, request: Request, session: SessionDep, redis: RedisDep
) -> DeviceTokens:
    """Log in from the phone app. Makes a device (with its push token, if the app has one
    yet) and returns tokens tied to it: they stop working when the device is removed (from
    the app, Settings, or log out everywhere). Same limits and errors as `/auth/login`.

    With the app's id for its install (`device.client_id`), a device of yours with that id is
    used again (updated with the fields of `device` sent) rather than another made, so a
    login retried after its answer was lost doesn't leave a second device."""
    user = await check_login(request, session, redis, body.email, body.password, "device")
    device = await devices.register(session, user, body.device)
    return DeviceTokens(**_tokens(user, device.id).model_dump(), device_id=device.id)


@router.post("/device-pair", status_code=status.HTTP_201_CREATED)
async def device_pair(
    body: DevicePair, request: Request, session: SessionDep, redis: RedisDep
) -> DeviceTokens:
    """Log in from the phone app with a QR code's pairing code instead of a password (see
    "Logging in with a QR code" in the docs): the same device and tokens as
    `/auth/device-login` (`client_id` included). A code works once, within 5 minutes of
    being made, while its user's logins are those of then. 401 for a wrong, used or expired
    code, 403 for an inactive user, 429 after too many failures from your address (counted
    with failed logins).

    A phone that sent its `client_id` can send the same code again for 2 minutes after using
    it (a login whose answer was lost): it gets the same device, logged in again."""
    limits = rate_limit.pairing_limits(client_ip(request))
    if wait := await run_in_threadpool(rate_limit.hit, redis, limits):
        auth_events.login(request, "pairing", "rate_limited")
        raise too_many(wait, "failed logins")
    client_id = body.device.client_id
    if client_id:
        # Before using the code, so a retry waits here until the first use (still storing its
        # device) commits, and then finds that device.
        await devices.lock_client(session, client_id)
    claim = await run_in_threadpool(pairing.redeem, redis, body.code, client_id)
    user = await session.get(User, claim.user_id) if claim else None
    # A retry gets back the device the first use made, never a new one: none (removed since,
    # from Settings or the app; or the first use failed), the code is used up.
    if (
        claim is not None
        and user is not None
        and claim.retry
        and not (client_id and await devices.has_client(session, user.id, client_id))
    ):
        claim = None
    if claim is None or user is None or user.session_epoch != claim.session_epoch:
        auth_events.login(request, "pairing", "failure")
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "That code is wrong, used or expired: show a new one on Settings.",
        )
    await run_in_threadpool(rate_limit.refund, redis, limits)
    if not user.is_active:
        auth_events.login(request, "pairing", "inactive")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Inactive user")
    auth_events.login(request, "pairing", "success")
    device = await devices.register(session, user, body.device)
    return DeviceTokens(**_tokens(user, device.id).model_dump(), device_id=device.id)


@router.post("/refresh")
async def refresh(body: RefreshRequest, request: Request, session: SessionDep) -> TokenPair:
    try:
        claims = decode_claims(body.refresh_token, "refresh")
    except InvalidTokenError:
        auth_events.login(request, "refresh", "failure")
        raise CREDENTIALS_ERROR from None
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active or not claims.current_for(user.session_epoch):
        auth_events.login(request, "refresh", "failure")
        raise CREDENTIALS_ERROR
    if claims.device_id is not None:
        device = await devices.get(session, user.id, claims.device_id)
        if device is None:  # removed: that phone is logged out
            auth_events.login(request, "refresh", "failure")
            raise CREDENTIALS_ERROR
        await devices.touch(session, device)
    auth_events.login(request, "refresh", "success")
    return _tokens(user, claims.device_id)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(request: Request, session: SessionDep, user: CurrentUser) -> Response:
    """End every login you have: all access and refresh tokens, and web GUI sessions,
    including this one. API keys aren't affected (revoke those separately)."""
    await users.log_out_everywhere(session, user)
    auth_events.logout_everywhere(request, "self")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
