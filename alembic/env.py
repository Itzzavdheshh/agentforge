"""Alembic async migration environment supporting SQLite and PostgreSQL."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from agentforge.config import get_settings
from agentforge.storage.db import prepare_database_url_and_connect_args
from agentforge.storage.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _configured_url() -> str:
    # Honor programmatic URL override if set by tests or CLI (`-x url=...`), else unpooled URL.
    override = config.get_main_option("sqlalchemy.url")
    if override and override != "sqlite+aiosqlite:///./agentforge.db":
        return override
    return get_settings().migration_database_url


def run_migrations_offline() -> None:
    """Run migrations in offline SQL generation mode."""
    url, _ = prepare_database_url_and_connect_args(_configured_url())
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations inside an active synchronous connection wrapper."""
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations against an async SQLAlchemy engine."""
    normalized_url, connect_args = prepare_database_url_and_connect_args(_configured_url())
    connectable = create_async_engine(
        normalized_url,
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in online async mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
