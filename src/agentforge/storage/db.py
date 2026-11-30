"""Async SQLAlchemy engine, SQLite WAL setup, and seed helpers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from agentforge.storage.models import (
    GLOBAL_BUDGET_LOCK_ROW_ID,
    OPERATOR_CONTROLS_ROW_ID,
    Base,
    RuntimeState,
    utc_now,
)


def is_sqlite_url(database_url: str) -> bool:
    return database_url.lower().startswith("sqlite")


def create_db_engine(database_url: str) -> AsyncEngine:
    engine = create_async_engine(database_url, echo=False, future=True)
    if is_sqlite_url(database_url):
        @event.listens_for(engine.sync_engine, "connect")
        def _configure_sqlite(dbapi_conn: Any, _conn_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.close()

        @event.listens_for(engine.sync_engine, "begin")
        def _on_sqlite_begin(conn: Any) -> None:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def get_dialect_name(session: AsyncSession) -> str:
    bind = session.get_bind()
    return str(bind.dialect.name).lower() if bind is not None else "sqlite"


@asynccontextmanager
async def begin_write_transaction(session: AsyncSession) -> AsyncIterator[None]:
    async with session.begin():
        yield


async def ensure_schema_and_seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = create_session_factory(engine)
    async with sf() as session:
        await ensure_runtime_rows(session)


async def ensure_runtime_rows(session: AsyncSession) -> None:
    now = utc_now()
    for row_id, reason in ((GLOBAL_BUDGET_LOCK_ROW_ID, "global_budget_lock"), (OPERATOR_CONTROLS_ROW_ID, "initial_controls")):
        if await session.get(RuntimeState, row_id) is None:
            session.add(RuntimeState(id=row_id, emergency_stop=False, updated_by="bootstrap", updated_reason=reason, updated_at=now))
    await session.commit()
