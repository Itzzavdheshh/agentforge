"""Official MCP SDK (v2 MCPServer) exposing readiness tools."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from agentforge.config import APP_NAME, APP_VERSION, MILESTONE_ID


def create_mcp_server() -> MCPServer[Any]:
    """Create a fresh MCPServer instance exposing ping and server_info."""
    mcp = MCPServer(
        name=APP_NAME,
        title="AgentForge MCP Server",
        description="Self-organising multi-agent orchestration server.",
        version=APP_VERSION,
    )

    @mcp.tool()
    def ping() -> dict[str, str]:
        """Confirm the AgentForge MCP server is responsive."""
        return {"status": "ok", "service": "agentforge", "version": APP_VERSION, "milestone": MILESTONE_ID}

    @mcp.tool()
    def server_info() -> dict[str, Any]:
        """Return safe readiness metadata for AgentForge and its MCP transport."""
        return {
            "service": "agentforge",
            "version": APP_VERSION,
            "milestone": MILESTONE_ID,
            "transport": "streamable-http",
            "endpoint": "/mcp",
            "auth_required": False,
        }

    return mcp
