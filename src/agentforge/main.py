"""FastAPI application entrypoint mounting Streamable HTTP MCP and /health."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings

from agentforge.config import APP_NAME, APP_VERSION, MILESTONE_ID, Settings, get_settings
from agentforge.http_security import StrictHostOriginMiddleware
from agentforge.mcp_server import create_mcp_server


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI + Streamable HTTP MCP application."""
    active_settings = settings or get_settings()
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
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan, redirect_slashes=False)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "agentforge", "version": APP_VERSION, "milestone": MILESTONE_ID}

    app.mount("/", protected_mcp)
    return app


app = create_app()
