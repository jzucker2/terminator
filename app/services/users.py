"""Accounts: sign-up (Admin's choice of who may, else SIGNUPS; invites), admin changes, "log
out everywhere" and deleting an account.

Shared by the API, the GUI and the CLI (the CLI wraps the async functions it needs).
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import column, delete, literal, table, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session, col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import SHOWN_AGAIN_FOR, decrypt, encrypt, hash_password
from app.models import Device, Invite, StravaAccount, StravaActivity, User
from app.models.invite import InvitePublic
from app.models.user import AdminUser, Preferences
from app.services import locks, server_settings, strava

INVITE_PREFIX = "inv"

log = structlog.get_logger(__name__)

SignupMode = Literal["open", "invite", "closed"]
SIGNUP_MODES: tuple[SignupMode, ...] = ("open", "invite", "closed")


def _mode(stored: object) -> tuple[SignupMode, bool]:
    """The sign-up mode, and whether a superuser chose it (else it's the SIGNUPS setting)."""
    for mode in SIGNUP_MODES:
        if stored == mode:
            return mode, True
    return get_settings().signups, False


async def signups(session: AsyncSession) -> tuple[SignupMode, bool]:
    """Who may sign up now: Admin's choice (the `signups` server setting) if one was made, else
    SIGNUPS. Read on every request, so a change applies at once, without a restart."""
    key = server_settings.SIGNUPS
    return _mode((await server_settings.aread(session, key))[key])


def signups_sync(session: Session) -> tuple[SignupMode, bool]:
    key = server_settings.SIGNUPS
    return _mode(server_settings.read(session, key)[key])


async def set_signups(
    session: AsyncSession, by: uuid.UUID, mode: SignupMode | None
) -> tuple[SignupMode, bool]:
    """Choose who may sign up, or (None) go back to the SIGNUPS setting."""
    if mode is None:
        await server_settings.clear(session, server_settings.SIGNUPS)
    else:
        await server_settings.write(session, by, {server_settings.SIGNUPS: mode})
    return await signups(session)


def set_signups_sync(session: Session, mode: SignupMode | None) -> tuple[SignupMode, bool]:
    """`set_signups` for the command line."""
    if mode is None:
        server_settings.clear_sync(session, server_settings.SIGNUPS)
    else:
        server_settings.write_sync(session, None, {server_settings.SIGNUPS: mode})
    return signups_sync(session)


class SignupError(ValueError):
    """A sign-up that isn't allowed. The message is safe to show. `kind` is "closed",
    "invite" (missing or bad code) or "taken" (email already registered)."""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


class InviteShownAlready(Exception):  # noqa: N818 (not an error in the request, a 409)
    """A retry (the same `client_id`) of making an invite more than SHOWN_AGAIN_FOR ago: the
    invite exists, and its code isn't shown again."""

    def __init__(self, invite_id: uuid.UUID) -> None:
        super().__init__(str(invite_id))
        self.invite_id = invite_id


class AdminError(ValueError):
    """An admin change that isn't allowed (such as locking yourself out)."""


def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


async def email_taken(session: AsyncSession, email: str) -> bool:
    found = await session.exec(select(User).where(User.email == email.lower()))
    return found.first() is not None


async def create_user(
    session: AsyncSession,
    email: str,
    password: str,
    full_name: str | None = None,
    *,
    superuser: bool = False,
    invite_code: str | None = None,
) -> User:
    """Add an account and commit. With `invite_code`, the invite is used up in the same
    transaction, so a code can't make two accounts. No SIGNUPS check: see `sign_up`."""
    email = email.lower()
    if await email_taken(session, email):
        raise SignupError("That email is already registered.", "taken")
    user = User(
        email=email,
        full_name=full_name,
        hashed_password=hash_password(password),
        is_superuser=superuser,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError:
        # The same email added meanwhile (two copies of one sign-up at once, say): taken, as
        # if the check above had seen it.
        await session.rollback()
        raise SignupError("That email is already registered.", "taken") from None
    if invite_code is not None:
        claimed = await session.exec(
            update(Invite)
            .where(
                col(Invite.code_hash) == hash_code(invite_code),
                col(Invite.used_at).is_(None),
                col(Invite.expires_at) > func.now(),
            )
            .values(used_at=func.now(), used_by=user.id)
            .returning(col(Invite.id))
        )
        if claimed.first() is None:
            await session.rollback()
            raise SignupError("That invite code isn't valid, or was already used.", "invite")
    await session.commit()
    await session.refresh(user)
    return user


async def sign_up(
    session: AsyncSession,
    email: str,
    password: str,
    full_name: str | None = None,
    invite_code: str | None = None,
) -> User:
    """Self-service sign-up, as `signups` allows."""
    mode, _ = await signups(session)
    if mode == "closed":
        raise SignupError("Sign-ups are closed. Ask an admin for an account.", "closed")
    if mode == "invite" and not (invite_code and invite_code.strip()):
        raise SignupError("Sign-ups need an invite code. Ask an admin for one.", "invite")
    return await create_user(
        session,
        email,
        password,
        full_name,
        invite_code=invite_code if mode == "invite" else None,
    )


async def _end_logins(
    session: AsyncSession, user_id: uuid.UUID, keep_device: uuid.UUID | None
) -> int:
    """Bump the user's `session_epoch` and remove their devices (but `keep_device`), in the
    caller's transaction. Returns the new epoch."""
    epoch: int = (
        await session.exec(
            update(User)
            .where(col(User.id) == user_id)
            .values(session_epoch=col(User.session_epoch) + 1)
            .returning(col(User.session_epoch))
        )
    ).scalar_one()
    # Devices' logins have just ended too; with them go their push tokens.
    gone = delete(Device).where(col(Device.user_id) == user_id)
    if keep_device is not None:
        gone = gone.where(col(Device.id) != keep_device)
    await session.exec(gone)
    return epoch


async def log_out_everywhere(
    session: AsyncSession, user: User, keep_device: uuid.UUID | None = None
) -> None:
    """Invalidate every login and token the user has (see TokenClaims).

    Bumped in the database (`session_epoch + 1`), not from the loaded value, so overlapping
    calls each move it on: two can't both write the same number and leave a token issued in
    between still current. `user` gets the new value, for a caller that starts a new session.
    `keep_device`: a phone's device that stays (it gets new tokens from the caller).
    """
    epoch = await _end_logins(session, user.id, keep_device)
    await session.commit()
    set_committed_value(user, "session_epoch", epoch)


class PasswordNotChanged(Exception):  # noqa: N818 (a refusal, not a fault)
    """Something changed since the current password was checked: `wrong`, the password itself
    (so the one given isn't the current one any more), or `ended`, the login changing it
    (logged out everywhere, or its phone removed)."""

    def __init__(self, reason: Literal["wrong", "ended"]) -> None:
        super().__init__(reason)
        self.reason = reason


async def change_password(
    session: AsyncSession,
    user: User,
    new: str,
    *,
    checked_hash: str,
    keep_device: uuid.UUID | None = None,
) -> None:
    """Set a new password and end every login the user has (other browsers, the API's tokens,
    phones), so a stolen one stops working, in one transaction: never one without the other.
    The caller starts the login it keeps: a web session, or new tokens (for `keep_device`, the
    phone that changed it). Check the current password first, with
    `rate_limit.password_again`, against `checked_hash`.

    Holds the user's row while it checks nothing moved since (the password, the login: its
    epoch, and the phone's device, which `devices.remove` can't take away meanwhile, since it
    holds the user's row first too), so of two changes at once only the first goes through.
    Only the user's row is locked before the devices, never a device first, so this can't
    deadlock with a phone logging in. Raises PasswordNotChanged."""
    hashed = await run_in_threadpool(hash_password, new)  # slow: before the lock
    await locks.hold_user(session, user.id)
    stored_hash, stored_epoch = (
        await session.exec(
            select(User.hashed_password, User.session_epoch).where(col(User.id) == user.id)
        )
    ).one()
    reason: Literal["wrong", "ended"] | None = None
    if stored_epoch != user.session_epoch or (
        keep_device is not None
        and (await session.exec(select(Device.id).where(col(Device.id) == keep_device))).first()
        is None
    ):
        reason = "ended"
    elif stored_hash != checked_hash:
        reason = "wrong"
    if reason is not None:
        await session.commit()  # release the lock (a rollback would expire the caller's objects)
        raise PasswordNotChanged(reason)
    await session.exec(update(User).where(col(User.id) == user.id).values(hashed_password=hashed))
    epoch = await _end_logins(session, user.id, keep_device)
    await session.commit()
    set_committed_value(user, "hashed_password", hashed)
    set_committed_value(user, "session_epoch", epoch)


class UnknownTimeZoneError(ValueError):
    """A time zone Postgres doesn't know (Python's does: Preferences checks that), which
    would make every query that buckets times in it fail."""


async def _postgres_knows(session: AsyncSession, name: str) -> bool:
    names = table("pg_timezone_names", column("name"))
    found = await session.exec(select(literal(1)).select_from(names).where(names.c.name == name))
    return found.first() is not None


async def set_preferences(session: AsyncSession, user: User, prefs: Preferences) -> None:
    """Display preferences (week start, units, ...). Fields left None stay as they are.
    Raises UnknownTimeZoneError for a `time_zone` the database doesn't know, changing
    nothing."""
    zone = prefs.time_zone
    if zone and zone != user.time_zone and not await _postgres_knows(session, zone):
        raise UnknownTimeZoneError(zone)
    columns = {"activity_columns", "gear_columns"}
    exclude = columns | {"measurement_goals"}
    for field, value in prefs.model_dump(exclude_none=True, exclude=exclude).items():
        setattr(user, field, value)
    if prefs.measurement_goals is not None:
        goals = dict(user.measurement_goals or {})  # a new dict, so the change is saved
        for kind, goal in prefs.measurement_goals.items():
            if goal is None:
                goals.pop(kind.value, None)
            else:
                goals[kind.value] = goal.value
        user.measurement_goals = goals
    if prefs.daily_step_goal == 0:
        user.daily_step_goal = None  # 0 removes it
    if prefs.time_zone == "":
        user.time_zone = None  # back to the server's
    for field in columns:
        picked = getattr(prefs, field)
        if picked is not None:
            # Stored as plain names; [] means the defaults (stored as None, so they follow
            # any change to the defaults).
            setattr(user, field, list(dict.fromkeys(c.value for c in picked)) or None)
    session.add(user)
    await session.commit()


# --- Admin --------------------------------------------------------------------------


async def list_users(session: AsyncSession) -> list[AdminUser]:
    counts = (
        select(col(StravaActivity.user_id).label("user_id"), func.count().label("n"))
        .group_by(col(StravaActivity.user_id))
        .subquery()
    )
    rows = await session.exec(
        select(  # type: ignore[call-overload]
            User,
            StravaAccount.firstname,
            StravaAccount.lastname,
            col(StravaAccount.id).is_not(None),
            func.coalesce(counts.c.n, 0),
        )
        .outerjoin(StravaAccount, col(StravaAccount.user_id) == col(User.id))
        .outerjoin(counts, counts.c.user_id == col(User.id))
        .order_by(col(User.created_at))
    )
    users = []
    for user, first, last, linked, n in rows:
        athlete = (" ".join(p for p in (first, last) if p) or "linked") if linked else None
        users.append(
            AdminUser.model_validate(user, update={"strava_athlete": athlete, "activity_count": n})
        )
    return users


async def set_active(session: AsyncSession, actor: User, target: User, active: bool) -> None:
    """Activate or deactivate an account. Not your own, so there's always someone left to
    undo it. (Superuser rights are only granted from the CLI, never here.)"""
    if target.id == actor.id and not active:
        raise AdminError("You can't deactivate yourself.")
    target.is_active = active
    session.add(target)
    await session.commit()


def invite_shown_again_key(invite_id: uuid.UUID) -> str:
    """The Redis key holding a new invite's encrypted code, for a retry, for SHOWN_AGAIN_FOR."""
    return f"invites:shown-again:{invite_id}"


async def _invite_by_client_id(
    session: AsyncSession, actor_id: uuid.UUID, client_id: str | None
) -> Invite | None:
    if client_id is None:
        return None
    query = select(Invite).where(Invite.created_by == actor_id, Invite.client_id == client_id)
    return (await session.exec(query)).first()


def _keep_code(redis: Redis, invite_id: uuid.UUID, code: str) -> None:
    """Keep a new invite's code, encrypted, for a retry of its request (sync: via threadpool)."""
    try:
        redis.set(invite_shown_again_key(invite_id), encrypt(code), ex=SHOWN_AGAIN_FOR)
    except RedisError:
        # The invite is still made; a retry of this request would get 409 instead of its code.
        log.warning("users.invite_code_not_kept", invite_id=str(invite_id))


async def _invite_again(invite: Invite, redis: Redis) -> tuple[Invite, str, bool]:
    """An invite made before with this `client_id`, for a retry: with its code while the copy
    is kept, else InviteShownAlready."""
    try:
        stored = await run_in_threadpool(redis.get, invite_shown_again_key(invite.id))
    except RedisError:
        log.warning("users.invite_code_unavailable", invite_id=str(invite.id))
        stored = None
    if not isinstance(stored, bytes | str):
        raise InviteShownAlready(invite.id)
    text = stored.decode() if isinstance(stored, bytes) else stored
    return invite, decrypt(text), False


async def create_invite(
    session: AsyncSession,
    redis: Redis,
    actor: User,
    note: str | None,
    expires_in_days: int,
    client_id: str | None = None,
) -> tuple[Invite, str, bool]:
    """A new invite, committed. Returns it, its code (to show: only a hash is stored) and
    whether it's new.

    With a `client_id` the actor made an invite with already (a retry whose answer was lost),
    that invite is returned as it is, whatever the rest of the request says, with its code
    while a copy is kept (SHOWN_AGAIN_FOR, encrypted in Redis, never in the database); after
    that, InviteShownAlready."""
    if found := await _invite_by_client_id(session, actor.id, client_id):
        return await _invite_again(found, redis)
    code = f"{INVITE_PREFIX}_{secrets.token_urlsafe(16)}"
    invite = Invite(
        code_hash=hash_code(code),
        note=(note or "").strip() or None,
        created_by=actor.id,
        expires_at=datetime.now(UTC) + timedelta(days=expires_in_days),
        client_id=client_id,
    )
    if client_id is not None:
        # The copy for a retry goes in before the row (its id is already set), so a copy of
        # this request that finds the row finds the code too, and before the lock below, so the
        # lock is never held waiting on Redis. One whose invite isn't made (another copy made
        # it first) is never read, and expires.
        await run_in_threadpool(_keep_code, redis, invite.id, code)
        # Two copies at once go one at a time, holding the actor's row: the second finds the
        # invite the first made. The commit releases it.
        await locks.hold_user(session, actor.id)
        if found := await _invite_by_client_id(session, actor.id, client_id):
            await session.commit()  # release the lock
            return await _invite_again(found, redis)
    session.add(invite)
    await session.commit()
    await session.refresh(invite)
    return invite, code, True


async def list_invites(session: AsyncSession) -> list[InvitePublic]:
    """Newest first, with who used each."""
    rows = await session.exec(
        select(Invite, User.email)
        .outerjoin(User, col(User.id) == col(Invite.used_by))
        .order_by(col(Invite.created_at).desc())
    )
    return [
        InvitePublic.model_validate(invite, update={"used_by_email": email})
        for invite, email in rows
    ]


async def delete_invite(session: AsyncSession, invite_id: uuid.UUID) -> bool:
    invite = await session.get(Invite, invite_id)
    if invite is None:
        return False
    await session.delete(invite)
    await session.commit()
    return True


async def user_counts(session: AsyncSession) -> dict[str, int]:
    """For the users gauge."""
    row = (
        await session.exec(
            select(
                func.count().filter(col(User.is_active)),
                func.count().filter(col(User.is_active).is_(False)),
                func.count().filter(col(User.is_superuser), col(User.is_active)),
            )
        )
    ).one()
    linked = (await session.exec(select(func.count()).select_from(StravaAccount))).one()
    return {"active": row[0], "inactive": row[1], "superuser": row[2], "strava_linked": linked}


class StravaRevokeError(Exception):
    """Revoking our access at Strava failed (it couldn't be reached, say): nothing was
    deleted."""


def delete_user(session: Session, user_id: uuid.UUID) -> None:
    """Delete a user and everything of theirs, for good (sync: the CLI, or via
    `delete_account`). Revokes our access at Strava first, deleting what came from it
    (`strava.revoke_and_unlink`); if that fails it raises `StravaRevokeError` and nothing is
    deleted, so it can be tried again. The rest goes with the user's row: activities, gear,
    weather and air quality, devices, webhooks, API keys, injuries and their check-ins,
    presets and preferences."""
    try:
        strava.revoke_and_unlink(session, user_id)
    except Exception as error:
        raise StravaRevokeError from error
    session.exec(delete(User).where(col(User.id) == user_id))
    session.commit()


async def delete_account(user: User) -> None:
    """A user deleting their own account (the GUI and the API). See `delete_user`."""
    user_id = user.id

    def _delete() -> None:
        with sync_session() as sync:
            delete_user(sync, user_id)

    await run_in_threadpool(_delete)
