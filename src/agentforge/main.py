"""FastAPI application entrypoint mounting Streamable HTTP MCP, /health, and /ready."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Response, status
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text
from starlette.types import Receive, Scope, Send

from agentforge.config import (
    APP_NAME,
    APP_VERSION,
    MILESTONE_ID,
    Settings,
    configure_logging,
    get_settings,
)
from agentforge.dashboard_api import create_dashboard_app
from agentforge.http_security import StrictHostOriginMiddleware
from agentforge.jobs.budget import BudgetReservationService
from agentforge.jobs.runner import BackgroundJobDispatcher
from agentforge.llm.base import LLMProvider
from agentforge.mcp_server import create_mcp_server
from agentforge.security.operator import is_emergency_stop_active
from agentforge.security.ratelimit import RateLimitMiddleware, SlidingWindowRateLimiter
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed
from agentforge.task_service import TaskApplicationService
from agentforge.tools.registry import CapabilityRegistry

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    llm_provider: LLMProvider | None = None,
    registry: CapabilityRegistry | None = None,
) -> FastAPI:
    """Create and configure the FastAPI + Streamable HTTP MCP application."""
    active_settings = settings or get_settings()
    configure_logging(active_settings)

    engine = create_db_engine(active_settings.database_url)
    session_factory = create_session_factory(engine)

    dispatcher: BackgroundJobDispatcher | None = (
        BackgroundJobDispatcher(
            settings=active_settings,
            session_factory=session_factory,
            llm=llm_provider,
            registry=registry,
        )
        if active_settings.enable_background_worker
        else None
    )

    circuit_status_fn = (
        dispatcher._llm.circuit_status
        if dispatcher is not None
        else (llm_provider.circuit_status if llm_provider is not None else None)
    )
    task_service = TaskApplicationService(
        session_factory=session_factory,
        settings=active_settings,
        on_job_enqueued=dispatcher.notify_new_job if dispatcher is not None else None,
        circuit_status_fn=circuit_status_fn,
        worker_running_fn=(lambda: dispatcher.is_running) if dispatcher is not None else None,
    )
    mcp_server = create_mcp_server(
        session_factory=session_factory,
        settings=active_settings,
        on_job_enqueued=dispatcher.notify_new_job if dispatcher is not None else None,
        task_service=task_service,
    )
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
    dashboard_app = create_dashboard_app(task_service=task_service, settings=active_settings)

    async def protected_router(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "") == "/mcp":
            await mcp_starlette_app(scope, receive, send)
            return
        await dashboard_app(scope, receive, send)

    rate_limiter = SlidingWindowRateLimiter(
        limit=active_settings.rate_limit_requests_per_window,
        window_seconds=active_settings.rate_limit_window_seconds,
    )
    rate_limited_surface = RateLimitMiddleware(
        protected_router,
        limiter=rate_limiter,
        trusted_proxy_ips=active_settings.trusted_proxy_ips,
        trusted_proxy_hops=active_settings.trusted_proxy_hops,
        enabled=active_settings.rate_limit_enabled,
    )
    protected_root_app = StrictHostOriginMiddleware(
        rate_limited_surface,
        allowed_hosts=active_settings.allowed_hosts,
        allowed_origins=active_settings.allowed_origins,
        enabled=active_settings.enable_dns_rebinding_protection,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        await ensure_schema_and_seed(engine)
        app_instance.state.db_engine = engine
        app_instance.state.session_factory = session_factory
        app_instance.state.dispatcher = dispatcher
        app_instance.state.dashboard_app = dashboard_app
        if dispatcher is not None:
            await dispatcher.start()
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            if dispatcher is not None:
                await dispatcher.stop()
            await engine.dispose()

    app = FastAPI(
        title=APP_NAME,
        version=APP_VERSION,
        lifespan=lifespan,
        redirect_slashes=False,
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Liveness health check returning service metadata with zero sensitive fields."""
        return {
            "status": "ok",
            "service": "agentforge",
            "version": APP_VERSION,
            "milestone": MILESTONE_ID,
        }

    @app.get("/ready")
    async def ready(response: Response) -> dict[str, Any]:
        """Read-only readiness probe verifying DB connectivity and non-sensitive budget state."""
        try:
            async with session_factory() as session:
                await session.execute(text("SELECT 1"))
                stop_active = await is_emergency_stop_active(session, active_settings)
                rolling = await BudgetReservationService(active_settings).get_rolling_24h_summary(
                    session
                )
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
            return {
                "status": "not_ready",
                "database": "unavailable",
            }

    # Mount at "/" after explicit FastAPI routes so `/mcp` & `/dashboard` enforce host/origin/RL.
    app.mount("/", protected_root_app)
    return app


app = create_app()
