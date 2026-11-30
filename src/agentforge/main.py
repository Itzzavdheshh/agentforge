"""FastAPI application entrypoint mounting Streamable HTTP MCP, /health, and /ready."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Response, status
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text

from agentforge.config import APP_NAME, APP_VERSION, MILESTONE_ID, Settings, configure_logging, get_settings
from agentforge.http_security import StrictHostOriginMiddleware
from agentforge.jobs.budget import BudgetReservationService
from agentforge.mcp_server import create_mcp_server
from agentforge.security.operator import is_emergency_stop_active
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or get_settings()
    configure_logging(active_settings)
    engine = create_db_engine(active_settings.database_url)
    session_factory = create_session_factory(engine)
    mcp_server = create_mcp_server()
    sdk_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=active_settings.enable_dns_rebinding_protection,
        allowed_hosts=active_settings.allowed_hosts,
        allowed_origins=active_settings.allowed_origins,
    )
    mcp_starlette_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=sdk_security,
        max_request_body_size=active_settings.max_request_body_bytes,
        host=active_settings.host,
    )
    protected_mcp = StrictHostOriginMiddleware(
        mcp_starlette_app,
        allowed_hosts=active_settings.allowed_hosts,
        allowed_origins=active_settings.allowed_origins,
        enabled=active_settings.enable_dns_rebinding_protection,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        await ensure_schema_and_seed(engine)
        app_instance.state.db_engine = engine
        app_instance.state.session_factory = session_factory
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            await engine.dispose()

    app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan, redirect_slashes=False)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "agentforge", "version": APP_VERSION, "milestone": MILESTONE_ID}

    @app.get("/ready")
    async def ready(response: Response) -> dict[str, Any]:
        try:
            async with session_factory() as session:
                await session.execute(text("SELECT 1"))
                stop_active = await is_emergency_stop_active(session, active_settings)
                rolling = await BudgetReservationService(active_settings).get_rolling_24h_summary(session)
            return {
                "status": "degraded" if stop_active else "ready",
                "database": "ok",
                "emergency_stop": stop_active,
                "rolling_24h_tokens_used_or_reserved": rolling.total_tokens,
                "rolling_24h_tokens_limit": active_settings.global_24h_budget_tokens,
                "rolling_24h_estimated_cost_usd": round(rolling.total_cost_usd, 6),
                "rolling_24h_cost_limit_usd": active_settings.global_24h_budget_usd,
            }
        except Exception:
            logger.exception("Readiness check failed")
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "not_ready", "database": "unavailable"}

    app.mount("/", protected_mcp)
    return app


app = create_app()
