"""Official MCP SDK (v2 MCPServer) exposing readiness and M7 task/comparison tools."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import APP_NAME, APP_VERSION, Settings, get_settings
from agentforge.storage.db import create_db_engine, create_session_factory
from agentforge.task_service import TaskApplicationService


def create_mcp_server(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    settings: Settings | None = None,
    on_job_enqueued: Callable[[], None] | None = None,
    task_service: TaskApplicationService | None = None,
) -> MCPServer[Any]:
    """Create a fresh MCPServer instance exposing readiness, task, trace, and baseline tools."""
    active_settings = settings or get_settings()
    active_sf = session_factory or create_session_factory(
        create_db_engine(active_settings.database_url)
    )
    svc = task_service or TaskApplicationService(
        session_factory=active_sf,
        settings=active_settings,
        on_job_enqueued=on_job_enqueued,
    )

    mcp = MCPServer(
        name=APP_NAME,
        title="AgentForge MCP Server",
        description=(
            "Self-organising multi-agent orchestration server with isolated 3-way verification "
            "and durable evidence tracking."
        ),
        version=APP_VERSION,
    )

    @mcp.tool()
    def ping() -> dict[str, str]:
        """Confirm the AgentForge MCP server is responsive."""
        return svc.ping_payload()

    @mcp.tool()
    def server_info() -> dict[str, Any]:
        """Return safe readiness metadata for AgentForge and its MCP transport."""
        return svc.server_info_payload()

    @mcp.tool()
    async def run_task(
        prompt: str,
        mode: str = "multi_agent",
        idempotency_key: str | None = None,
        budget_tokens: int | None = None,
        budget_usd: float | None = None,
    ) -> dict[str, Any]:
        """Enqueue a multi-agent (or single-agent) task asynchronously and return its job_id."""
        return await svc.submit_job(
            prompt=prompt,
            mode=mode,
            idempotency_key=idempotency_key,
            budget_tokens=budget_tokens,
            budget_usd=budget_usd,
        )

    @mcp.tool()
    async def run_single_agent(
        prompt: str,
        idempotency_key: str | None = None,
        budget_tokens: int | None = None,
        budget_usd: float | None = None,
    ) -> dict[str, Any]:
        """Enqueue a standalone SingleAgentBaseline parity run on shared tools and budget."""
        return await svc.submit_job(
            prompt=prompt,
            mode="single_agent",
            idempotency_key=idempotency_key,
            budget_tokens=budget_tokens,
            budget_usd=budget_usd,
        )

    @mcp.tool()
    async def get_task_status(job_id: str) -> dict[str, Any]:
        """Retrieve current asynchronous progress metrics strictly scoped to `job_id`."""
        return await svc.get_task_status(job_id)

    @mcp.tool()
    async def get_task_result(job_id: str) -> dict[str, Any]:
        """Return the strict 12-field verified research output contract for `job_id`."""
        return await svc.get_task_result(job_id)

    @mcp.tool()
    async def get_task_trace(job_id: str) -> dict[str, Any]:
        """Return sanitized DAG, claim revision, message, event, and billing trace for `job_id`."""
        return await svc.get_task_trace(job_id)

    @mcp.tool()
    async def compare_runs(
        multi_agent_job_id: str,
        single_agent_job_id: str,
    ) -> dict[str, Any]:
        """Compare multi-agent verified orchestration vs SingleAgentBaseline parity metrics."""
        return await svc.compare_runs(
            multi_agent_job_id=multi_agent_job_id,
            single_agent_job_id=single_agent_job_id,
        )

    return mcp
