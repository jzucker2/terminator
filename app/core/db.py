from collections.abc import AsyncIterator, Iterator
from functools import lru_cache

from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlmodel import Session, create_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings

# One psycopg (v3) URL drives both engines: async for the API, sync for the
# RQ worker and Alembic. Engines are created lazily so that forked RQ work
# horses and tests each get their own connection pool.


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
