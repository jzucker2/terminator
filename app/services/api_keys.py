"""API keys for machines, such as Prometheus scraping /metrics.

A key looks like `tk_<prefix>_<secret>`. The prefix identifies the key (it's stored and
shown in listings); the whole key is stored only as a SHA-256 hash. A fast hash is enough
here, unlike for passwords: the secret is 256 random bits, so it can't be guessed from the
hash. The plain key is returned once, when it's created.

Creating keys (`new_api_key`) is shared by the API and the CLI; each adds and commits it
with its own session.
"""

import hashlib
import hmac
import secrets
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import ApiKey, User
from app.models.api_key import SUPERUSER_SCOPES, ApiKeyPublic, ApiKeyScope

KEY_PREFIX = "tk"
# last_used_at is written at most this often, so a scrape every few seconds doesn't mean a
# database write every few seconds.
LAST_USED_RESOLUTION = timedelta(minutes=1)


class ApiKeyError(ValueError):
    """A key can't be created as asked."""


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


async def create_own(
    session: AsyncSession, user: User, name: str, scope: ApiKeyScope
) -> tuple[ApiKeyPublic, str]:
    """A new key of the user's with only `scope` (never a superuser one), and the key itself,
    shown only now. Raises ApiKeyError at OWN_MAX keys."""
    if scope in SUPERUSER_SCOPES:
        raise ApiKeyError(f"scope {scope.value} isn't one users make for themselves")
    if len(await list_own(session, user, scope)) >= OWN_MAX:
        raise ApiKeyError(f"You have {OWN_MAX} keys: revoke one first.")
    row, key = new_api_key(user, name, [scope], None)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return ApiKeyPublic.model_validate(row, update={"owner_email": user.email}), key


async def revoke_own(session: AsyncSession, user: User, key_id: uuid.UUID) -> bool:
    """Revoke one of the user's own keys. False if they have no such key."""
    row = await session.get(ApiKey, key_id)
    if row is None or row.user_id != user.id:
        return False
    return await revoke(session, key_id)
