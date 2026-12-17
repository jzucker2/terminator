"""Row locks shared by services, so they're taken the same way everywhere."""

import uuid

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import User


async def hold_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Hold the user's row until the transaction ends, so changes to their logins (a password
    change, removing a device, logging out everywhere) go one at a time.

    `FOR NO KEY UPDATE`, never `FOR UPDATE`: inserting a row that refers to the user (a phone
    logging in adds a device) takes `FOR KEY SHARE` on it, which `FOR UPDATE` would block. A
    login that has already locked another device (moving its push token) would then wait for
    us while we wait to delete that device: a deadlock. Log out everywhere's `UPDATE` of the
    epoch takes this same lock, so all three still wait for each other."""
    await session.exec(
        select(User.id).where(col(User.id) == user_id).with_for_update(key_share=True)
    )
