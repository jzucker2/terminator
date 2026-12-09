import os
from collections.abc import AsyncIterator, Iterator
from functools import lru_cache

from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlmodel import Session, create_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings

# One psycopg (v3) URL drives both engines: async for the API, sync for the
# RQ worker and Alembic. Engines are created lazily, and a forked process (an RQ
# work horse) drops the pools it inherited (see _after_fork), so it never uses
# its parent's connections: the worker reads the database itself during
# maintenance (the nightly trickle's setting), before forking horses.


@lru_cache
def get_async_engine() -> AsyncEngine:
    return create_async_engine(get_settings().database_url, pool_pre_ping=True)


@lru_cache
def get_sync_engine() -> Engine:
    return create_engine(get_settings().database_url, pool_pre_ping=True)


@lru_cache
def _async_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_async_engine(), class_=AsyncSession, expire_on_commit=False)


async def get_async_session() -> AsyncIterator[AsyncSession]:
    async with _async_sessionmaker()() as session:
        yield session


def sync_session() -> Session:
    return Session(get_sync_engine(), expire_on_commit=False)


def iter_sync_session() -> Iterator[Session]:
    with sync_session() as session:
        yield session


def _after_fork() -> None:
    """In a forked child: forget the parent's pooled connections without closing them (they're
    still the parent's), so the child opens its own. SQLAlchemy's recipe for forking."""
    if get_sync_engine.cache_info().currsize:
        get_sync_engine().dispose(close=False)
    if get_async_engine.cache_info().currsize:
        get_async_engine().sync_engine.dispose(close=False)


os.register_at_fork(after_in_child=_after_fork)
