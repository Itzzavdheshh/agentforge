"""Private operator-only EMERGENCY_STOP control (never exposed over public MCP/HTTP)."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings, get_settings
from agentforge.storage.db import (
    begin_write_transaction,
    create_db_engine,
    create_session_factory,
    ensure_runtime_rows,
    get_dialect_name,
)
from agentforge.storage.models import OPERATOR_CONTROLS_ROW_ID, RuntimeState, utc_now


class OperatorAuthError(PermissionError):
    """Raised when an operator control call fails token verification."""


async def is_emergency_stop_active(session: AsyncSession, settings: Settings) -> bool:
    """Return True if either static env or persisted operator emergency_stop is enabled."""
    if settings.emergency_stop:
        return True
    row = await session.get(RuntimeState, OPERATOR_CONTROLS_ROW_ID)
    return bool(row is not None and row.emergency_stop)


async def set_emergency_stop(
    session: AsyncSession,
    *,
    enabled: bool,
    operator_id: str,
    reason: str,
    settings: Settings,
    provided_token: str | None = None,
    require_token_if_configured: bool = True,
) -> RuntimeState:
    """Update persisted EMERGENCY_STOP state exclusively through private operator control."""
    configured = settings.operator_admin_token
    if require_token_if_configured and configured is not None:
        expected = configured.get_secret_value()
        if not provided_token or not hmac.compare_digest(provided_token, expected):
            raise OperatorAuthError("Invalid or missing operator admin token.")

    use_for_update = get_dialect_name(session) != "sqlite"
    async with begin_write_transaction(session):
        stmt = select(RuntimeState).where(RuntimeState.id == OPERATOR_CONTROLS_ROW_ID)
        if use_for_update:
            stmt = stmt.with_for_update()
        row = (await session.execute(stmt)).scalar_one_or_none()
        now = utc_now()
        if row is None:
            row = RuntimeState(
                id=OPERATOR_CONTROLS_ROW_ID,
                emergency_stop=enabled,
                updated_by=operator_id,
                updated_reason=reason,
                updated_at=now,
            )
            session.add(row)
        else:
            row.emergency_stop = enabled
            row.updated_by = operator_id
            row.updated_reason = reason
            row.updated_at = now
        return row


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            await ensure_runtime_rows(session)
            if args.action == "status":
                active = await is_emergency_stop_active(session, settings)
                print(f"emergency_stop={active}")
                return 0
            enabled = args.action == "enable"
            row = await set_emergency_stop(
                session,
                enabled=enabled,
                operator_id=args.operator_id,
                reason=args.reason,
                settings=settings,
                require_token_if_configured=False,
            )
            print(f"emergency_stop={row.emergency_stop} updated_by={row.updated_by}")
            return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="AgentForge private operator EMERGENCY_STOP CLI")
    parser.add_argument("action", choices=["status", "enable", "disable"])
    parser.add_argument("--operator-id", default="local-operator")
    parser.add_argument("--reason", default="manual_cli_change")
    parsed = parser.parse_args()
    return asyncio.run(_run_cli(parsed))


if __name__ == "__main__":
    sys.exit(main())
