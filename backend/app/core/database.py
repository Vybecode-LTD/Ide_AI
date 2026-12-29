"""
database.py — Async SQLAlchemy engine and session factory.
Provides get_db() async dependency for FastAPI route injection.
"""
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings

def engine_options(url: str) -> dict:
    """Connection-pool options for ``create_async_engine``.

    ``pool_pre_ping`` tests a pooled connection before handing it out and
    replaces it if the server has gone away. Without it, the first requests
    after any PostgreSQL restart fail on a dead connection.
    ``pool_recycle`` retires connections before an idle timeout in front of
    the database can cut them silently.

    Pool sizing applies to PostgreSQL only: the in-memory SQLite engine the
    tests use has a single-connection pool that rejects those arguments.
    """
    options: dict = {"pool_pre_ping": True}
    if url.startswith("postgresql"):
        options.update(
            pool_size=settings.DB_POOL_SIZE,
            max_overflow=settings.DB_MAX_OVERFLOW,
            pool_timeout=settings.DB_POOL_TIMEOUT_SECONDS,
            pool_recycle=settings.DB_POOL_RECYCLE_SECONDS,
        )
    return options


engine = create_async_engine(
    settings.async_database_url,
    echo=(settings.ENVIRONMENT == "development"),
    future=True,
    **engine_options(settings.async_database_url),
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """Base class for all ORM models.

    ``eager_defaults`` makes every flush read server-generated values back
    with the statement itself (RETURNING on PostgreSQL). Without it, an
    UPDATE leaves ``updated_at`` (``onupdate=func.now()``) expired, and a
    route that returns the object fails while the response is serialized:
    the lazy load runs outside the async context, raises ``MissingGreenlet``,
    and ``get_db`` rolls the edit back. A model that sets its own
    ``__mapper_args__`` must keep this key
    (``tests/test_request_scoped_writes.py`` checks every model).
    """

    __mapper_args__ = {"eager_defaults": True}


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
