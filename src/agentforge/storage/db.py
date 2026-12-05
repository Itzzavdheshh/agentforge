"""Async database engine, dialect-aware write locking, and singleton row seeding."""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import event
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agentforge.storage.models import (
    GLOBAL_BUDGET_LOCK_ROW_ID,
    OPERATOR_CONTROLS_ROW_ID,
    Base,
    RuntimeState,
    utc_now,
)


def is_sqlite_url(database_url: str) -> bool:
    """Return True when targeting a SQLite SQLAlchemy dialect."""
    return database_url.lower().startswith("sqlite")


def is_postgresql_url(database_url: str) -> bool:
    """Return True when targeting a PostgreSQL SQLAlchemy dialect."""
    return database_url.lower().startswith("postgresql")


def prepare_database_url_and_connect_args(database_url: str) -> tuple[str, dict[str, Any]]:
    """Normalize SQLite/PostgreSQL URLs for async drivers and extract safe `connect_args`."""
    raw = database_url.strip()
    lower = raw.lower()
    connect_args: dict[str, Any] = {}

    if lower.startswith("sqlite"):
        connect_args["timeout"] = 30.0
        return raw, connect_args

    normalized = raw
    if lower.startswith("postgres://"):
        normalized = "postgresql+asyncpg://" + raw[len("postgres://") :]
    elif lower.startswith("postgresql://"):
        normalized = "postgresql+asyncpg://" + raw[len("postgresql://") :]
    elif lower.startswith("postgresql+psycopg2://"):
        normalized = "postgresql+asyncpg://" + raw[len("postgresql+psycopg2://") :]

    split = urlsplit(normalized)
    host_lower = (split.hostname or "").lower()
    if "-pooler." in host_lower or host_lower.startswith("pooler."):
        # Neon/PgBouncer transaction-mode poolers reject named asyncpg prepared statements.
        connect_args["statement_cache_size"] = 0

    if split.query:
        query_items = parse_qsl(split.query, keep_blank_values=True)
        query_map = {k.lower(): v for k, v in query_items}
        sslmode = query_map.get("sslmode", "").lower()
        sslrootcert = query_map.get("sslrootcert") or None

        if sslmode == "disable":
            connect_args["ssl"] = False
        elif sslmode in ("allow", "prefer", "require"):
            if sslrootcert:
                ctx = ssl.create_default_context(cafile=sslrootcert)
                ctx.check_hostname = False
                connect_args["ssl"] = ctx
            else:
                connect_args["ssl"] = sslmode
        elif sslmode == "verify-ca":
            ctx = ssl.create_default_context(cafile=sslrootcert)
            ctx.check_hostname = False
            connect_args["ssl"] = ctx
        elif sslmode == "verify-full":
            connect_args["ssl"] = (
                ssl.create_default_context(cafile=sslrootcert) if sslrootcert else True
            )

        kept_params: list[tuple[str, str]] = []
        for k, v in query_items:
            k_low = k.lower()
            if k_low in ("sslmode", "channel_binding") or (
                k_low == "sslrootcert"
                and sslmode in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
            ):
                # asyncpg rejects `channel_binding` as an unknown GUC, and requires explicit `ssl`
                # / `SSLContext` mapping so verify-ca/verify-full work without root.crt.
                continue
            kept_params.append((k, v))
        normalized = urlunsplit(
            (split.scheme, split.netloc, split.path, urlencode(kept_params), split.fragment)
        )

    return normalized, connect_args


def create_db_engine(database_url: str) -> AsyncEngine:
    """Create dialect-configured AsyncEngine (WAL, foreign keys, explicit BEGIN on SQLite)."""
    normalized_url, connect_args = prepare_database_url_and_connect_args(database_url)
    engine_kwargs: dict[str, Any] = {
        "future": True,
        "pool_pre_ping": True,
        "connect_args": connect_args,
    }
    if is_postgresql_url(normalized_url):
        engine_kwargs["pool_size"] = 5
        engine_kwargs["max_overflow"] = 10
        engine_kwargs["pool_recycle"] = 240

    engine = create_async_engine(normalized_url, **engine_kwargs)

    if is_sqlite_url(database_url):
        @event.listens_for(engine.sync_engine, "connect")
        def _configure_sqlite(dbapi_conn: Any, _conn_record: Any) -> None:
            # Disable Python sqlite3 implicit transactions so BEGIN / BEGIN IMMEDIATE
            # are controlled explicitly by SQLAlchemy's begin event hook.
            dbapi_conn.isolation_level = None
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

        @event.listens_for(engine.sync_engine, "begin")
        def _on_sqlite_begin(conn: Any) -> None:
            if conn.get_execution_options().get("sqlite_immediate", False):
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                conn.exec_driver_sql("BEGIN")

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Return async_sessionmaker bound to engine."""
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


def get_dialect_name(session: AsyncSession) -> str:
    """Return lowercase SQLAlchemy dialect name (`sqlite`, `postgresql`, etc.)."""
    bind = session.get_bind()
    return bind.dialect.name.lower()


@asynccontextmanager
async def begin_write_transaction(session: AsyncSession) -> AsyncIterator[None]:
    """Open a write-serialized transaction appropriate to the active DB dialect.

    - SQLite: issues `BEGIN IMMEDIATE` before any SELECT so concurrent writers serialize.
    - PostgreSQL: opens a transaction where callers acquire row locks via `SELECT ... FOR UPDATE`.
    """
    if session.in_transaction():
        raise RuntimeError(
            "begin_write_transaction must be entered on a clean session outside an active txn"
        )
    dialect = get_dialect_name(session)
    async with session.begin():
        if dialect == "sqlite":
            # Finish SQLite connection+BEGIN IMMEDIATE cleanly before propagating cancel so
            # SessionTransaction always tracks RootTransaction for rollback on cancellation.
            conn_task = asyncio.create_task(
                session.connection(execution_options={"sqlite_immediate": True})
            )
            cancelled_during_begin = False
            while not conn_task.done():
                try:
                    await asyncio.shield(conn_task)
                except asyncio.CancelledError:
                    cancelled_during_begin = True
            conn_task.result()
            if cancelled_during_begin:
                raise asyncio.CancelledError
        yield


async def ensure_schema_and_seed(engine: AsyncEngine) -> None:
    """Create missing tables (test helper) and ensure singleton runtime_state rows exist."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)
    async with session_factory() as session:
        await ensure_runtime_rows(session)


async def ensure_runtime_rows(session: AsyncSession) -> None:
    """Idempotently seed singleton `global_24h_budget` and `operator_controls` rows."""
    now = utc_now()
    dialect = get_dialect_name(session)
    rows = [
        {
            "id": GLOBAL_BUDGET_LOCK_ROW_ID,
            "emergency_stop": False,
            "updated_by": "system",
            "updated_reason": "initial_seed",
            "updated_at": now,
        },
        {
            "id": OPERATOR_CONTROLS_ROW_ID,
            "emergency_stop": False,
            "updated_by": "system",
            "updated_reason": "initial_seed",
            "updated_at": now,
        },
    ]
    if dialect == "sqlite":
        async with begin_write_transaction(session):
            for row in rows:
                stmt = (
                    sqlite_insert(RuntimeState)
                    .values(**row)
                    .on_conflict_do_nothing(index_elements=["id"])
                )
                await session.execute(stmt)
    elif dialect == "postgresql":
        async with begin_write_transaction(session):
            for row in rows:
                pg_stmt = (
                    pg_insert(RuntimeState)
                    .values(**row)
                    .on_conflict_do_nothing(index_elements=["id"])
                )
                await session.execute(pg_stmt)
    else:
        async with begin_write_transaction(session):
            for row in rows:
                existing = await session.get(RuntimeState, row["id"])
                if existing is None:
                    session.add(RuntimeState(**row))
