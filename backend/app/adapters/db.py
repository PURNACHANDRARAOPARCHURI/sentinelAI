"""SQL adapter implementing DatabasePort (Neon managed, postgres:16 self-host, SQLite for unit tests)."""

from __future__ import annotations

import ssl
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.adapters.resilience import CircuitBreaker

T = TypeVar("T")

_LIBPQ_ONLY_PARAMS = {"sslmode", "channel_binding", "options", "target_session_attrs"}


def normalize_url(url: str) -> tuple[str, bool]:
    """Force the asyncpg driver and strip libpq-only params asyncpg rejects.

    Returns (url, wants_ssl). Neon hosts always get TLS (sslmode=require semantics or stricter).
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    sslmode = query.get("sslmode")
    query = {k: v for k, v in query.items() if k not in _LIBPQ_ONLY_PARAMS}
    host = parts.hostname or ""
    wants_ssl = sslmode in {"require", "verify-ca", "verify-full"} or host.endswith(".neon.tech")
    return urlunsplit(parts._replace(query=urlencode(query))), wants_ssl


def is_pooled(url: str) -> bool:
    return "-pooler." in (urlsplit(url).hostname or "")


class SqlDatabase:
    """Implements DatabasePort over any SQLAlchemy async engine."""

    def __init__(self, engine: AsyncEngine, *, timeout_s: float, name: str) -> None:
        self.engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.breaker = CircuitBreaker(
            name=name,
            timeout_s=timeout_s,
            cooldown_s=10,
            passthrough=(
                sa_exc.IntegrityError,
                sa_exc.DataError,
                sa_exc.ProgrammingError,
                sa_exc.NoResultFound,
                sa_exc.MultipleResultsFound,
            ),
        )

    # ------------------------------------------------------------ factories
    @classmethod
    def postgres(
        cls,
        url: str,
        *,
        pool_size: int = 5,
        max_overflow: int = 3,
        pooled_prepared_statements: bool = False,
        timeout_s: float = 2.0,
        name: str = "neon",
    ) -> SqlDatabase:
        """Neon (pooled or direct) or the self-host postgres:16 container."""
        clean_url, wants_ssl = normalize_url(url)
        connect_args: dict = {"timeout": timeout_s, "command_timeout": max(timeout_s * 5, 10)}
        if wants_ssl:
            connect_args["ssl"] = ssl.create_default_context()  # verifies the server certificate
        if is_pooled(clean_url) and not pooled_prepared_statements:
            # PgBouncer transaction mode: no client statement cache, unique statement names.
            connect_args["statement_cache_size"] = 0
            connect_args["prepared_statement_name_func"] = lambda: f"__s_{uuid.uuid4().hex}__"
            clean_url += ("&" if "?" in clean_url else "?") + "prepared_statement_cache_size=0"
        engine = create_async_engine(
            clean_url,
            pool_size=pool_size,  # small on purpose: Neon free tier connection limits
            max_overflow=max_overflow,
            pool_pre_ping=True,
            pool_recycle=240,  # Neon scale-to-zero closes idle connections
            connect_args=connect_args,
        )
        return cls(engine, timeout_s=timeout_s, name=name)

    @classmethod
    def sqlite_memory(cls, timeout_s: float = 5.0) -> SqlDatabase:
        import sqlite3

        from sqlalchemy import event
        from sqlalchemy.pool import StaticPool

        # A NAMED shared-cache in-memory database, kept alive by a plain `keeper` connection for the life of
        # this object. With a bare ":memory:" URL, a query cancelled by the breaker timeout makes SQLAlchemy
        # discard the connection, and the replacement opens a NEW, empty database ("no such table" forever).
        uri = f"file:sentinel-{uuid.uuid4().hex}?mode=memory&cache=shared"
        keeper = sqlite3.connect(uri, uri=True, check_same_thread=False)
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{uri}&uri=true",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )

        # enforce foreign keys like PostgreSQL does (SQLite ignores them by default), so tests and the
        # in-memory dev server catch insert-ordering bugs instead of production
        @event.listens_for(engine.sync_engine, "connect")
        def _fk_on(dbapi_conn: Any, _rec: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        db = cls(engine, timeout_s=timeout_s, name="postgres")
        db._keeper = keeper  # type: ignore[attr-defined]  # holds the shared in-memory database open
        return db

    # ------------------------------------------------------------ port methods
    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self._sessions() as s:
            yield s

    async def run(self, fn: Callable[[AsyncSession], Awaitable[T]], timeout_s: float | None = None) -> T:
        """Unit of work: one session, one commit, guarded by timeout + circuit breaker."""

        async def _do() -> T:
            async with self._sessions() as s:
                result = await fn(s)
                await s.commit()
                return result

        return await self.breaker.call(_do, timeout_s)

    async def ping(self) -> float:
        start = time.perf_counter()

        async def _q(s: AsyncSession) -> None:
            await s.execute(text("SELECT 1"))

        await self.run(_q)
        return (time.perf_counter() - start) * 1000

    async def close(self) -> None:
        await self.engine.dispose()
        if (keeper := getattr(self, "_keeper", None)) is not None:
            keeper.close()
