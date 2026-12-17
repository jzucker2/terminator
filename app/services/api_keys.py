"""API keys for machines, such as Prometheus scraping /metrics.

A key looks like `tk_<prefix>_<secret>`. The prefix identifies the key (it's stored and
shown in listings); the whole key is stored only as a SHA-256 hash. A fast hash is enough
here, unlike for passwords: the secret is 256 random bits, so it can't be guessed from the
hash. The plain key is returned once, when it's created.

Creating keys (`new_api_key`) is shared by the API and the CLI; each adds and commits it
with its own session. `create` adds one with a client's own id (`client_id`): a retry of the
request gets the same key back for SHOWN_AGAIN_FOR, from an encrypted copy kept in Redis that
long (never in the database), and KeyShownAlready after that.
"""

import hashlib
import hmac
import secrets
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import structlog
from redis import Redis
from redis.exceptions import RedisError
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.security import SHOWN_AGAIN_FOR, decrypt, encrypt
from app.models import ApiKey, User
from app.models.api_key import SUPERUSER_SCOPES, ApiKeyPublic, ApiKeyScope
from app.services import locks

KEY_PREFIX = "tk"
# last_used_at is written at most this often, so a scrape every few seconds doesn't mean a
# database write every few seconds.
LAST_USED_RESOLUTION = timedelta(minutes=1)


log = structlog.get_logger(__name__)


class ApiKeyError(ValueError):
    """A key can't be created as asked."""


class KeyShownAlready(Exception):  # noqa: N818 (not an error in the request, a 409)
    """A retry (the same `client_id`) of making a key more than SHOWN_AGAIN_FOR ago: the key
    exists, and isn't shown again."""


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def split_key(key: str) -> str | None:
    """The prefix of a well-formed key, else None."""
    parts = key.split("_", 2)
    if len(parts) != 3 or parts[0] != KEY_PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1]


def new_api_key(
    owner: User,
    name: str,
    scopes: Iterable[ApiKeyScope],
    expires_in_days: int | None = None,
) -> tuple[ApiKey, str]:
    """Build a key for `owner`. Returns (row to add and commit, plain key to show once)."""
    scope_set = sorted(set(scopes))
    if not scope_set:
        raise ApiKeyError("a key needs at least one scope")
    if not owner.is_active:
        raise ApiKeyError(f"user {owner.email} is inactive")
    if not owner.is_superuser and SUPERUSER_SCOPES & set(scope_set):
        needs = ", ".join(sorted(SUPERUSER_SCOPES & set(scope_set)))
        raise ApiKeyError(f"only a superuser can own a key with scope {needs}")
    prefix = secrets.token_hex(6)
    key = f"{KEY_PREFIX}_{prefix}_{secrets.token_urlsafe(32)}"
    expires_at = datetime.now(UTC) + timedelta(days=expires_in_days) if expires_in_days else None
    row = ApiKey(
        user_id=owner.id,
        name=name,
        prefix=prefix,
        key_hash=hash_key(key),
        scopes=[s.value for s in scope_set],
        expires_at=expires_at,
    )
    return row, key


def usable(key: ApiKey, owner: User | None, scope: ApiKeyScope, now: datetime) -> bool:
    """Whether a stored key, owned by `owner`, may be used for `scope` right now."""
    if key.revoked_at is not None or (key.expires_at is not None and key.expires_at <= now):
        return False
    if owner is None or not owner.is_active or scope.value not in key.scopes:
        return False
    return owner.is_superuser or scope not in SUPERUSER_SCOPES


async def authenticate(session: AsyncSession, key: str, scope: ApiKeyScope) -> ApiKey | None:
    """The stored key matching `key`, if it may be used for `scope`; records its use."""
    prefix = split_key(key)
    if prefix is None:
        return None
    row = (await session.exec(select(ApiKey).where(ApiKey.prefix == prefix))).first()
    if row is None or not hmac.compare_digest(row.key_hash, hash_key(key)):
        return None
    now = datetime.now(UTC)
    if not usable(row, await session.get(User, row.user_id), scope, now):
        return None
    if row.last_used_at is None or now - row.last_used_at >= LAST_USED_RESOLUTION:
        row.last_used_at = now
        session.add(row)
        await session.commit()
    return row


async def list_keys(
    session: AsyncSession, *, name: str | None = None, include_revoked: bool = False
) -> list[ApiKeyPublic]:
    """Every user's keys, newest first, with each owner's email. Never the keys themselves.
    `name` keeps keys whose name contains it, in any case."""
    query = (
        select(ApiKey, User.email)
        .join(User, col(User.id) == col(ApiKey.user_id))
        .order_by(col(ApiKey.created_at).desc())
    )
    if not include_revoked:
        query = query.where(col(ApiKey.revoked_at).is_(None))
    if name:
        # Escape LIKE's wildcards so "_" and "%" in the filter match themselves.
        pattern = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(col(ApiKey.name).ilike(f"%{pattern}%", escape="\\"))
    return [
        ApiKeyPublic.model_validate(key, update={"owner_email": email})
        for key, email in await session.exec(query)
    ]


async def revoke(session: AsyncSession, key_id: uuid.UUID) -> bool:
    """Revoke a key (it stops working at once; the row is kept). False if there's no such key.
    Revoking twice is harmless."""
    row = await session.get(ApiKey, key_id)
    if row is None:
        return False
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        session.add(row)
        await session.commit()
    return True


# Keys any user may make for themselves (on Integrations, for Apple Health), as opposed to the
# superusers' keys on Settings and in the CLI. At most OWN_MAX unrevoked ones each.
OWN_MAX = 5


async def list_own(session: AsyncSession, user: User, scope: ApiKeyScope) -> list[ApiKeyPublic]:
    """The user's unrevoked keys with exactly `scope`, newest first."""
    rows = await session.exec(
        select(ApiKey)
        .where(ApiKey.user_id == user.id)
        .where(col(ApiKey.revoked_at).is_(None))
        .where(col(ApiKey.scopes) == [scope.value])
        .order_by(col(ApiKey.created_at).desc())
    )
    return [ApiKeyPublic.model_validate(row, update={"owner_email": user.email}) for row in rows]


def shown_again_key(key_id: uuid.UUID) -> str:
    """The Redis key holding a new key's encrypted copy, for a retry, for SHOWN_AGAIN_FOR."""
    return f"api-keys:shown-again:{key_id}"


async def _by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str | None
) -> ApiKey | None:
    if client_id is None:
        return None
    query = select(ApiKey).where(ApiKey.user_id == user_id, ApiKey.client_id == client_id)
    return (await session.exec(query)).first()


def _keep_copy(redis: Redis, key_id: uuid.UUID, key: str) -> None:
    """Keep a new key, encrypted, for a retry of its request (sync: call via threadpool)."""
    try:
        redis.set(shown_again_key(key_id), encrypt(key), ex=SHOWN_AGAIN_FOR)
    except RedisError:
        # The key is still made; a retry of this request would get 409 instead of it.
        log.warning("api_keys.shown_again_not_kept", key_id=str(key_id))


async def _again(row: ApiKey, owner: User, redis: Redis) -> tuple[ApiKeyPublic, str, bool]:
    """A key made before with this `client_id`, for a retry: the key itself while its copy is
    kept, else KeyShownAlready."""
    try:
        stored = await run_in_threadpool(redis.get, shown_again_key(row.id))
    except RedisError:
        log.warning("api_keys.shown_again_unavailable", key_id=str(row.id))
        stored = None
    if not isinstance(stored, bytes | str):
        raise KeyShownAlready
    text = stored.decode() if isinstance(stored, bytes) else stored
    public = ApiKeyPublic.model_validate(row, update={"owner_email": owner.email})
    return public, decrypt(text), False


async def create(
    session: AsyncSession,
    redis: Redis,
    owner: User,
    name: str,
    scopes: Iterable[ApiKeyScope],
    expires_in_days: int | None = None,
    *,
    client_id: str | None = None,
    own_max: int | None = None,
) -> tuple[ApiKeyPublic, str, bool]:
    """Make a key for `owner` and commit it. Returns it, the key itself (to show), and whether
    it's new. `own_max`: refuse when the owner has that many unrevoked keys of these scopes.

    With a `client_id` the owner made a key with already (a retry whose answer was lost), that
    key is returned as it is, whatever the rest of the request says, with the key itself while
    its copy is kept (SHOWN_AGAIN_FOR); after that, KeyShownAlready. Raises ApiKeyError."""
    if found := await _by_client_id(session, owner.id, client_id):
        return await _again(found, owner, redis)
    row, key = new_api_key(owner, name, scopes, expires_in_days)  # checks; nothing stored yet
    row.client_id = client_id
    if client_id is not None:
        # The copy for a retry goes in before the row (its id is already set), so a copy of this
        # request that finds the row finds the key too, and before the lock below, so the lock is
        # never held waiting on Redis. One whose key isn't made (refused, or another copy made
        # it first) is never read, and expires.
        await run_in_threadpool(_keep_copy, redis, row.id, key)
    # Count and add holding the owner's row, so keys made at the same moment go one at a time:
    # none passes the cap, and a copy of this request that waited here finds the key the first
    # one made. The commit releases it.
    await locks.hold_user(session, owner.id)  # never FOR UPDATE: a phone logging in waits on it
    if found := await _by_client_id(session, owner.id, client_id):
        await session.commit()  # release the lock (a rollback would expire the caller's objects)
        return await _again(found, owner, redis)
    if own_max is not None:
        count = (
            await session.exec(
                select(func.count())
                .where(col(ApiKey.user_id) == owner.id)
                .where(col(ApiKey.revoked_at).is_(None))
                .where(col(ApiKey.scopes) == row.scopes)
            )
        ).one()
        if count >= own_max:
            await session.commit()
            raise ApiKeyError(f"You have {own_max} keys: revoke one first.")
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return ApiKeyPublic.model_validate(row, update={"owner_email": owner.email}), key, True


async def create_own(
    session: AsyncSession,
    redis: Redis,
    user: User,
    name: str,
    scope: ApiKeyScope,
    client_id: str | None = None,
) -> tuple[ApiKeyPublic, str, bool]:
    """A new key of the user's with only `scope` (never a superuser one), the key itself,
    shown only now (or to a retry, as `create` says), and whether it's new. Raises ApiKeyError
    at OWN_MAX keys."""
    if scope in SUPERUSER_SCOPES:
        raise ApiKeyError(f"scope {scope.value} isn't one users make for themselves")
    return await create(session, redis, user, name, [scope], client_id=client_id, own_max=OWN_MAX)


async def revoke_own(session: AsyncSession, user: User, key_id: uuid.UUID) -> bool:
    """Revoke one of the user's own keys. False if they have no such key."""
    row = await session.get(ApiKey, key_id)
    if row is None or row.user_id != user.id:
        return False
    return await revoke(session, key_id)
