"""Alembic env: always uses the DIRECT connection (never the PgBouncer pooler)."""

from __future__ import annotations

import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters.db import SqlDatabase
from app.config import get_settings
from app.db.models import Base

target_metadata = Base.metadata


def _engine() -> AsyncEngine:
    s = get_settings()
    url = s.database_direct_url
    if not url:
        raise RuntimeError("DATABASE_DIRECT_URL / NEON_DIRECT_URL is not set")
    return SqlDatabase.postgres(url, pool_size=1, max_overflow=0, timeout_s=30, name="migrate").engine


def _run(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = _engine()
    async with engine.connect() as conn:
        await conn.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    context.configure(url="postgresql://offline", target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(run_migrations_online())
