"""
test_database_engine.py — the engine's connection-health settings (A-1).

A pooled connection dies whenever PostgreSQL restarts. Without a liveness
check the next request that draws it from the pool fails. These tests pin
the engine options, and, when a real PostgreSQL is available, prove the
behaviour end to end:

    TEST_POSTGRES_URL=postgresql+asyncpg://ci@127.0.0.1:55433/postgres \
        poetry run python -m pytest tests/test_database_engine.py -rs

The end-to-end tests end every other session on that database, so point the
variable at a throwaway database only. CI sets it for the Tests step.
"""
import os

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import engine, engine_options

POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "")
needs_postgres = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="TEST_POSTGRES_URL is not set (a throwaway PostgreSQL is needed)",
)


class TestEngineOptions:
    def test_every_backend_checks_a_connection_before_using_it(self):
        for url in (
            "postgresql+asyncpg://u:p@db/x",
            "sqlite+aiosqlite:///:memory:",
        ):
            assert engine_options(url)["pool_pre_ping"] is True

    def test_postgres_pool_is_sized_and_recycled_explicitly(self):
        options = engine_options("postgresql+asyncpg://u:p@db/x")
        assert options["pool_size"] > 0
        assert options["max_overflow"] >= 0
        assert options["pool_timeout"] > 0
        # Recycle well inside any idle timeout a proxy in front of the
        # database may apply.
        assert 0 < options["pool_recycle"] <= 3600

    def test_sqlite_gets_no_pool_sizing(self):
        """SQLite's in-memory pool rejects sizing arguments outright."""
        options = engine_options("sqlite+aiosqlite:///:memory:")
        assert "pool_size" not in options
        assert "max_overflow" not in options

    def test_the_application_engine_is_built_with_the_liveness_check(self):
        assert engine.sync_engine.pool._pre_ping is True


async def _end_other_sessions() -> None:
    """Stand in for a PostgreSQL restart: end every other session."""
    killer = create_async_engine(POSTGRES_URL, poolclass=NullPool)
    try:
        async with killer.connect() as conn:
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE pid <> pg_backend_pid() "
                    "AND datname = current_database()"
                )
            )
    finally:
        await killer.dispose()


async def _query_after_restart(**options) -> int:
    """Pool one connection, end it server-side, then query again."""
    eng = create_async_engine(POSTGRES_URL, **options)
    try:
        async with eng.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
        # The connection is back in the pool. Now it dies on the server.
        await _end_other_sessions()
        async with eng.connect() as conn:
            return (await conn.execute(text("SELECT 2"))).scalar_one()
    finally:
        await eng.dispose()


@needs_postgres
class TestStaleConnectionAfterRestart:
    @pytest.mark.asyncio
    async def test_control_without_the_check_the_next_query_fails(self):
        """Positive control: proves this scenario can fail at all."""
        with pytest.raises(DBAPIError):
            await _query_after_restart(pool_pre_ping=False)

    @pytest.mark.asyncio
    async def test_with_the_application_options_the_next_query_succeeds(self):
        assert await _query_after_restart(**engine_options(POSTGRES_URL)) == 2
