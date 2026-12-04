"""Contract and HTTP security tests for the Milestone 1 Streamable HTTP MCP server."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.client import Client

from agentforge.config import MILESTONE_ID, Settings
from agentforge.main import create_app


@pytest.fixture
async def live_mcp_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[str, int]]:
    """Run the real FastAPI + MCPServer application on an ephemeral localhost port."""
    monkeypatch.chdir(tmp_path)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])

    settings = Settings(
        env="test",
        host="127.0.0.1",
        port=port,
        max_request_body_bytes=4096,
    )
    app = create_app(settings)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)

    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    base_url = f"http://127.0.0.1:{port}"

    async with httpx.AsyncClient() as probe:
        for _ in range(50):
            try:
                resp = await probe.get(f"{base_url}/health", timeout=0.5)
                if resp.status_code == 200:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(0.05)
        else:
            server.should_exit = True
            await serve_task
            sock.close()
            raise RuntimeError("Live Uvicorn test server failed to start in time")

    try:
        yield base_url, port
    finally:
        server.should_exit = True
        await serve_task
        sock.close()


async def test_health_endpoint_ok(live_mcp_server: tuple[str, int]) -> None:
    base_url, _ = live_mcp_server
    async with httpx.AsyncClient(follow_redirects=False) as client:
        response = await client.get(f"{base_url}/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"] == "agentforge"
    assert payload["milestone"] == MILESTONE_ID

    async with httpx.AsyncClient(follow_redirects=False) as client:
        ready_resp = await client.get(f"{base_url}/ready")
    assert ready_resp.status_code == 200
    ready_payload = ready_resp.json()
    assert ready_payload["database"] == "ok"
    assert ready_payload["emergency_stop"] is False


@pytest.mark.parametrize("client_mode", ["legacy", "auto"])
async def test_real_mcp_python_client_streamable_http_roundtrip(
    live_mcp_server: tuple[str, int], client_mode: str
) -> None:
    base_url, _ = live_mcp_server
    mcp_url = f"{base_url}/mcp"

    async with Client(mcp_url, mode=client_mode) as client:
        listed = await client.list_tools()
        tool_names = sorted(tool.name for tool in listed.tools)
        assert tool_names == [
            "compare_runs",
            "get_task_result",
            "get_task_status",
            "get_task_trace",
            "ping",
            "run_single_agent",
            "run_task",
            "server_info",
        ]

        ping_res = await client.call_tool("ping")
        assert ping_res.is_error is False
        ping_data = ping_res.structured_content or json.loads(ping_res.content[0].text)  # type: ignore[union-attr]
        assert ping_data["status"] == "ok"
        assert ping_data["service"] == "agentforge"
        assert ping_data["milestone"] == MILESTONE_ID

        info_res = await client.call_tool("server_info")
        assert info_res.is_error is False
        info_data: dict[str, Any] = info_res.structured_content or json.loads(
            info_res.content[0].text  # type: ignore[union-attr]
        )
        assert info_data["transport"] == "streamable-http"
        assert info_data["endpoint"] == "/mcp"
        assert info_data["auth_required"] is False
        assert "gemini_api_key" not in json.dumps(info_data)


async def test_legitimate_mcp_request_has_no_307_redirect_or_auth_error(
    live_mcp_server: tuple[str, int],
) -> None:
    base_url, port = live_mcp_server
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "contract-test", "version": "1.0"},
        },
    }
    async with httpx.AsyncClient(follow_redirects=False) as client:
        resp = await client.post(
            f"{base_url}/mcp",
            json=init_body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://localhost:{port}",
                "Accept": "application/json, text/event-stream",
            },
        )
    assert resp.status_code == 200
    assert resp.status_code not in (307, 308, 401, 403, 421)


@pytest.mark.parametrize(
    "bad_host",
    [
        "evil.example.com",
        "127.0.0.1:8000.evil.com",
        "localhost:invalidport",
    ],
)
async def test_invalid_or_suspicious_host_headers_are_rejected(
    live_mcp_server: tuple[str, int], bad_host: str
) -> None:
    base_url, _ = live_mcp_server
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "evil-host-test", "version": "1.0"},
        },
    }
    async with httpx.AsyncClient(follow_redirects=False) as client:
        resp = await client.post(
            f"{base_url}/mcp",
            json=init_body,
            headers={
                "Host": bad_host,
                "Accept": "application/json, text/event-stream",
            },
        )
    assert resp.status_code == 421


@pytest.mark.parametrize(
    "bad_origin",
    [
        "https://evil.example.com",
        "http://localhost:8000.evil.com",
        "null",
    ],
)
async def test_untrusted_origin_headers_are_rejected(
    live_mcp_server: tuple[str, int], bad_origin: str
) -> None:
    base_url, port = live_mcp_server
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "evil-origin-test", "version": "1.0"},
        },
    }
    async with httpx.AsyncClient(follow_redirects=False) as client:
        resp = await client.post(
            f"{base_url}/mcp",
            json=init_body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": bad_origin,
                "Accept": "application/json, text/event-stream",
            },
        )
    assert resp.status_code == 403


async def test_oversized_mcp_request_body_is_rejected_with_413(
    live_mcp_server: tuple[str, int],
) -> None:
    base_url, port = live_mcp_server
    oversized_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": "x" * 6000})
    async with httpx.AsyncClient(follow_redirects=False) as client:
        resp = await client.post(
            f"{base_url}/mcp",
            content=oversized_body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
    assert resp.status_code == 413
