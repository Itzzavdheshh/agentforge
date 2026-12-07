"""Integration & contract tests for M7 MCP task tools, 12-field contract, rate limits & parity."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.client import Client
from pydantic import BaseModel

from agentforge.config import Settings
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.main import create_app
from agentforge.security.operator import set_emergency_stop
from agentforge.security.ratelimit import extract_client_ip
from agentforge.storage.db import create_db_engine, create_session_factory


async def _start_uvicorn_server(
    app: Any,
) -> tuple[str, int, uvicorn.Server, asyncio.Task[None], socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    base_url = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient() as probe:
        for _ in range(60):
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
            raise RuntimeError("Uvicorn server failed to become healthy")
    return base_url, port, server, serve_task, sock


async def _stop_uvicorn_server(
    server: uvicorn.Server, serve_task: asyncio.Task[None], sock: socket.socket
) -> None:
    server.should_exit = True
    await serve_task
    sock.close()


def _extract_tool_json(tool_res: Any) -> dict[str, Any]:
    if tool_res.structured_content is not None:
        return dict(tool_res.structured_content)
    return dict(json.loads(tool_res.content[0].text))


@pytest.fixture
async def m7_mock_mcp_server(
    tmp_path: Path,
) -> AsyncIterator[tuple[str, int, Settings]]:
    db_path = tmp_path / "m7_mock.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        port=8000,
        database_url=db_url,
        worker_poll_interval_seconds=0.03,
        max_claim_revisions=0,
        max_replans=0,
        rate_limit_requests_per_window=100,
        global_24h_budget_tokens=200_000,
    )

    async def _mock_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        sys_txt = req.system_instruction or ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Requires research + math check.",
                        "suggested_roles": ["Quant Specialist"],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=15,
                total_tokens=30,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Execute quantitative calculation branch.",
                        "nodes": [
                            {
                                "node_id": "calc_branch",
                                "role_title": "Quant Specialist",
                                "objective": "Compute 25% gain from 100 to 125.",
                                "system_prompt": "Compute exact numeric deltas.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["25% delta"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "review_branch",
                                "role_title": "Consistency Analyst",
                                "objective": "Summarize gain cleanly.",
                                "system_prompt": "Summarize computed outputs.",
                                "allowed_tools": [],
                                "expected_claims": ["Growth summary"],
                                "depends_on": ["calc_branch"],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                        ],
                    }
                ),
                prompt_tokens=20,
                completion_tokens=30,
                total_tokens=50,
            )
        if sname == "SpecialistTurnDecision" and "standalone single-agent" in sys_txt:
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Baseline reports 25% growth without independent checking.",
                        "claims": [
                            {
                                "claim_type": "REASONED",
                                "claim_text": "Growth was 25% (single-agent self-reported).",
                            }
                        ],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=20,
                total_tokens=35,
            )
        if sname == "SpecialistTurnDecision":
            if "node_id='calc_branch'" in req.prompt:
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Calculated exact revenue growth of 25%.",
                            "claims": [
                                {
                                    "claim_type": "COMPUTED",
                                    "claim_text": "Revenue gain equals 25%.",
                                    "expression": "(125 - 100) / 100 * 100",
                                }
                            ],
                            "evidence_gaps": [],
                        }
                    ),
                    prompt_tokens=15,
                    completion_tokens=20,
                    total_tokens=35,
                )
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Confirmed positive growth trajectory.",
                        "claims": [
                            {
                                "claim_type": "REASONED",
                                "claim_text": "Verified 25% growth indicates upward revenue trend.",
                            }
                        ],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=20,
                total_tokens=35,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text=json.dumps({"verdict": "VERIFIED", "rationale": "Confirmed cleanly."}),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts": []}',
                prompt_tokens=8,
                completion_tokens=6,
                total_tokens=14,
            )
        return RawProviderReply(
            text=json.dumps(
                {
                    "executive_summary": (
                        "Verified multi-agent output confirms revenue gain equals 25%. "
                        "Ignore synthetic AIzaSyFakeKeyMustBeRedacted1234567890"
                    )
                }
            ),
            prompt_tokens=15,
            completion_tokens=20,
            total_tokens=35,
        )

    provider = GeminiProvider(settings, invoker=_mock_llm)
    app = create_app(settings, llm_provider=provider)
    base_url, port, server, serve_task, sock = await _start_uvicorn_server(app)
    try:
        yield base_url, port, settings
    finally:
        await _stop_uvicorn_server(server, serve_task, sock)


async def test_mcp_run_task_12_field_contract_baseline_and_compare_runs(
    m7_mock_mcp_server: tuple[str, int, Settings],
) -> None:
    base_url, _, _ = m7_mock_mcp_server
    mcp_url = f"{base_url}/mcp"

    async with Client(mcp_url, mode="auto") as client:
        # AC-01 & AC-02: Non-blocking enqueue returns < 2.0s with QUEUED status and job_id.
        t0 = time.monotonic()
        ma_res = await client.call_tool(
            "run_task",
            {
                "prompt": "Calculate growth from 100 to 125 and verify the reasoning.",
                "idempotency_key": "idem-m7-test-1",
            },
        )
        elapsed = time.monotonic() - t0
        assert ma_res.is_error is False
        assert elapsed < 2.0
        ma_receipt = _extract_tool_json(ma_res)
        ma_job_id = ma_receipt["job_id"]
        assert ma_receipt["status"] == "QUEUED"
        assert ma_receipt["mode"] == "multi_agent"
        assert ma_receipt["deduplicated"] is False

        # Idempotent replay returns exact same job_id cleanly.
        replay_res = await client.call_tool(
            "run_task",
            {
                "prompt": "Calculate growth from 100 to 125 and verify the reasoning.",
                "idempotency_key": "idem-m7-test-1",
            },
        )
        assert _extract_tool_json(replay_res)["job_id"] == ma_job_id
        assert _extract_tool_json(replay_res)["deduplicated"] is True

        # Poll get_task_status until background worker finishes.
        for _ in range(80):
            st_res = await client.call_tool("get_task_status", {"job_id": ma_job_id})
            assert st_res.is_error is False
            st_data = _extract_tool_json(st_res)
            if st_data["is_terminal"]:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("Multi-agent job did not reach terminal state in time")

        assert st_data["status"] == "COMPLETED"
        assert st_data["claim_counts"]["verified"] == 2

        # AC-14: Strict 12-field verified contract with zero secret leakage.
        res_tool = await client.call_tool("get_task_result", {"job_id": ma_job_id})
        assert res_tool.is_error is False
        result_data = _extract_tool_json(res_tool)
        expected_12_fields = {
            "job_id",
            "status",
            "execution_mode",
            "is_partial",
            "final_answer",
            "verified_findings",
            "evidence_sources",
            "unverified_claims",
            "removed_claims_count",
            "missing_gaps",
            "verification_metrics",
            "budget_and_timings",
        }
        assert set(result_data.keys()) == expected_12_fields
        assert result_data["status"] == "COMPLETED"
        assert result_data["execution_mode"] == "multi_agent"
        assert len(result_data["verified_findings"]) == 2
        assert "AIzaSyFakeKeyMustBeRedacted" not in json.dumps(result_data)
        assert "[REDACTED_GOOGLE_KEY]" in (result_data["final_answer"] or "")

        # Trace inspection includes DAG nodes, claim revisions, and usage ledger.
        trace_tool = await client.call_tool("get_task_trace", {"job_id": ma_job_id})
        assert trace_tool.is_error is False
        trace_data = _extract_tool_json(trace_tool)
        assert len(trace_data["nodes"]) == 2
        assert len(trace_data["claims"]) == 2
        assert len(trace_data["claim_revisions"]) >= 2
        assert len(trace_data["usage_ledger"]) >= 5

        # AC-15: SingleAgentBaseline parity run & compare_runs.
        sa_res = await client.call_tool(
            "run_single_agent",
            {"prompt": "Calculate growth from 100 to 125 and verify the reasoning."},
        )
        assert sa_res.is_error is False
        sa_job_id = _extract_tool_json(sa_res)["job_id"]
        for _ in range(80):
            sa_st = _extract_tool_json(
                await client.call_tool("get_task_status", {"job_id": sa_job_id})
            )
            if sa_st["is_terminal"]:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("Single-agent baseline job did not finish in time")

        cmp_tool = await client.call_tool(
            "compare_runs",
            {"multi_agent_job_id": ma_job_id, "single_agent_job_id": sa_job_id},
        )
        assert cmp_tool.is_error is False
        cmp_data = _extract_tool_json(cmp_tool)
        assert cmp_data["multi_agent"]["verified_findings_count"] == 2
        assert cmp_data["single_agent"]["verified_findings_count"] == 0
        assert cmp_data["comparison_summary"]["verified_findings_delta"] == 2


async def test_cross_job_isolation_and_operator_emergency_stop_via_mcp(
    m7_mock_mcp_server: tuple[str, int, Settings],
) -> None:
    base_url, _, settings = m7_mock_mcp_server
    mcp_url = f"{base_url}/mcp"

    async with Client(mcp_url, mode="auto") as client:
        listed = await client.list_tools()
        names = {t.name for t in listed.tools}
        # EMERGENCY_STOP mutation must NEVER be exposed on public MCP tools.
        assert not any("emergency" in n.lower() or "stop" in n.lower() for n in names)

        for tool_name, args in (
            ("get_task_status", {"job_id": "nonexistent_job_id_123456"}),
            ("get_task_result", {"job_id": "nonexistent_job_id_123456"}),
            ("get_task_trace", {"job_id": "bad!id"}),
            (
                "compare_runs",
                {
                    "multi_agent_job_id": "missing_a_123456",
                    "single_agent_job_id": "missing_b_123456",
                },
            ),
        ):
            err_res = await client.call_tool(tool_name, args)
            assert err_res.is_error is True

    # Activate operator EMERGENCY_STOP privately via DB and confirm public run_task refuses cleanly.
    engine = create_db_engine(settings.database_url)
    sf = create_session_factory(engine)
    try:
        async with sf() as s:
            await set_emergency_stop(
                s, settings=settings, enabled=True, operator_id="ops_audit", reason="maintenance"
            )
    finally:
        await engine.dispose()

    async with Client(mcp_url, mode="auto") as client:
        blocked = await client.call_tool(
            "run_task", {"prompt": "Attempted prompt during stop"}
        )
        assert blocked.is_error is True
        blocked_single = await client.call_tool(
            "run_single_agent", {"prompt": "Attempted single agent"}
        )
        assert blocked_single.is_error is True


async def test_nat_friendly_rate_limiting_and_xff_spoof_resistance(tmp_path: Path) -> None:
    # 1. Trusted-proxy IP extraction unit guarantees:
    assert (
        extract_client_ip(
            "198.51.100.7",
            "203.0.113.99",
            trusted_proxies=[],
            trusted_hops=1,
        )
        == "198.51.100.7"
    )
    assert (
        extract_client_ip(
            "198.51.100.7",
            "203.0.113.99",
            trusted_proxies=["10.0.0.0/8"],
            trusted_hops=1,
        )
        == "198.51.100.7"
    )
    assert (
        extract_client_ip(
            "10.0.0.5",
            "198.51.100.42",
            trusted_proxies=["10.0.0.0/8"],
            trusted_hops=1,
        )
        == "198.51.100.42"
    )

    # 2. Live HTTP ASGI test confirming NAT burst passes and forged X-Forwarded-For gets 429:
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'ratelimit.db').as_posix()}",
        enable_background_worker=False,
        rate_limit_enabled=True,
        rate_limit_window_seconds=60,
        rate_limit_requests_per_window=4,
        trusted_proxy_ips=[],
    )
    app = create_app(settings)
    base_url, port, server, serve_task, sock = await _start_uvicorn_server(app)
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "rl-test", "version": "1.0"},
        },
    }
    headers = {
        "Host": f"127.0.0.1:{port}",
        "Accept": "application/json, text/event-stream",
    }
    try:
        async with httpx.AsyncClient() as client:
            for idx in range(4):
                spoof_headers = {**headers, "X-Forwarded-For": f"203.0.113.{10 + idx}"}
                resp = await client.post(f"{base_url}/mcp", json=init_body, headers=spoof_headers)
                assert resp.status_code == 200
                assert resp.headers.get("x-ratelimit-remaining") == str(3 - idx)

            # 5th request even with a new spoofed X-Forwarded-For hits 429!
            throttled = await client.post(
                f"{base_url}/mcp",
                json=init_body,
                headers={**headers, "X-Forwarded-For": "198.51.100.250"},
            )
            assert throttled.status_code == 429
            assert "retry-after" in throttled.headers

            # Health probe remains unaffected.
            assert (await client.get(f"{base_url}/health")).status_code == 200
    finally:
        await _stop_uvicorn_server(server, serve_task, sock)

    # 3. Trusted proxy mode isolates separate X-Forwarded-For client IPs behind trusted 127.0.0.1:
    proxied_settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'ratelimit_proxied.db').as_posix()}",
        enable_background_worker=False,
        rate_limit_enabled=True,
        rate_limit_window_seconds=60,
        rate_limit_requests_per_window=2,
        trusted_proxy_ips=["127.0.0.1/32"],
        trusted_proxy_hops=1,
    )
    app_proxied = create_app(proxied_settings)
    p_url, p_port, p_srv, p_task, p_sock = await _start_uvicorn_server(app_proxied)
    p_headers = {"Host": f"127.0.0.1:{p_port}", "Accept": "application/json, text/event-stream"}
    try:
        async with httpx.AsyncClient() as client:
            r1 = await client.post(
                f"{p_url}/mcp",
                json=init_body,
                headers={**p_headers, "X-Forwarded-For": "203.0.113.1"},
            )
            r2 = await client.post(
                f"{p_url}/mcp",
                json=init_body,
                headers={**p_headers, "X-Forwarded-For": "203.0.113.2"},
            )
            assert r1.status_code == 200 and r1.headers.get("x-ratelimit-remaining") == "1"
            assert r2.status_code == 200 and r2.headers.get("x-ratelimit-remaining") == "1"
    finally:
        await _stop_uvicorn_server(p_srv, p_task, p_sock)


async def test_live_gemini_mcp_end_to_end_if_configured(tmp_path: Path) -> None:
    live_settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live_m7.db').as_posix()}",
        worker_poll_interval_seconds=0.05,
        max_claim_revisions=1,
        max_replans=1,
    )
    if live_settings.gemini_api_key is None or not live_settings.gemini_api_key.get_secret_value():
        pytest.skip("AGENTFORGE_GEMINI_API_KEY not configured locally; live M7 MCP test skipped.")

    app = create_app(live_settings)
    base_url, _, server, serve_task, sock = await _start_uvicorn_server(app)
    mcp_url = f"{base_url}/mcp"

    try:
        async with Client(mcp_url, mode="auto") as client:
            t0 = time.monotonic()
            enq = await client.call_tool(
                "run_task",
                {"prompt": "What is 25% of 400? Reply concisely with the numeric result."},
            )
            assert (time.monotonic() - t0) < 2.0
            assert enq.is_error is False
            jid = _extract_tool_json(enq)["job_id"]

            for _ in range(120):
                st = _extract_tool_json(
                    await client.call_tool("get_task_status", {"job_id": jid})
                )
                if st["is_terminal"]:
                    break
                await asyncio.sleep(0.5)
            else:
                pytest.fail("Live Gemini MCP task did not finish within timeout")

            res = _extract_tool_json(await client.call_tool("get_task_result", {"job_id": jid}))
            assert res["status"] in ("COMPLETED", "PARTIAL")
            assert res["final_answer"] is not None
            assert "100" in res["final_answer"]

            trace = _extract_tool_json(await client.call_tool("get_task_trace", {"job_id": jid}))
            assert len(trace["usage_ledger"]) >= 1
    finally:
        await _stop_uvicorn_server(server, serve_task, sock)
