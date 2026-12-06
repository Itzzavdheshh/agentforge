"""Integration and security tests for Stage 1 CI, Dashboard API/UI, and CSRF/isolation."""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from pydantic import BaseModel

from agentforge.config import Settings
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.main import create_app
from agentforge.security.operator import set_emergency_stop
from agentforge.storage.db import create_db_engine, create_session_factory

_REPO_ROOT = Path(__file__).resolve().parents[2]


async def _launch_server(
    app: Any,
) -> tuple[str, int, uvicorn.Server, asyncio.Task[None], socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False)
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    base_url = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient() as client:
        for _ in range(60):
            try:
                if (await client.get(f"{base_url}/health", timeout=0.5)).status_code == 200:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(0.05)
        else:
            server.should_exit = True
            await task
            sock.close()
            raise RuntimeError("Dashboard test server did not start in time")
    return base_url, port, server, task, sock


async def _shutdown_server(
    server: uvicorn.Server, task: asyncio.Task[None], sock: socket.socket
) -> None:
    server.should_exit = True
    await task
    sock.close()


def _build_mock_llm(settings: Settings) -> GeminiProvider:
    async def _invoker(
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
                        "rationale": "Dashboard multi-agent verification.",
                        "suggested_roles": ["Quant Specialist"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=15,
                total_tokens=25,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Compute delta and verify reasoning.",
                        "nodes": [
                            {
                                "node_id": "quant_1",
                                "role_title": "Quant Specialist",
                                "objective": "Compute 20% gain from 100 to 120.",
                                "system_prompt": "Show exact calculation.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["20% gain"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            }
                        ],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=20,
                total_tokens=35,
            )
        if sname == "SpecialistTurnDecision" and "standalone single-agent" in sys_txt:
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Baseline computed 20% unverified.",
                        "claims": [
                            {
                                "claim_type": "REASONED",
                                "claim_text": "Gain is 20% (unverified baseline).",
                            }
                        ],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=15,
                total_tokens=25,
            )
        if sname == "SpecialistTurnDecision":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Calculated 20% gain.",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "Gain equals 20%.",
                                "expression": "(120 - 100) / 100 * 100",
                            }
                        ],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=15,
                total_tokens=25,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text='{"verdict":"VERIFIED","rationale":"Verified cleanly."}',
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts":[]}', prompt_tokens=10, completion_tokens=5, total_tokens=15
            )
        return RawProviderReply(
            text=json.dumps(
                {
                    "executive_summary": (
                        "Verified 20% gain cleanly; leaked AIzaSyFakeKeyMustBeRedacted"
                    )
                }
            ),
            prompt_tokens=10,
            completion_tokens=15,
            total_tokens=25,
        )

    return GeminiProvider(settings, invoker=_invoker)


async def test_dashboard_ui_task_lifecycle_compare_and_security(tmp_path: Path) -> None:
    """Verify /dashboard assets, overview, submit->status->result->trace->compare, CSRF, and RL."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'dashboard.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.03,
        max_claim_revisions=0,
        max_replans=0,
        rate_limit_requests_per_window=40,
        gemini_api_key="AIzaSyFakeKeyMustBeRedacted",  # type: ignore[arg-type]
    )
    app = create_app(settings, llm_provider=_build_mock_llm(settings))
    base_url, port, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient() as client:
            # 1. HTML + static assets served with strict security headers and CSP.
            for page_path in ("/", "/dashboard"):
                page = await client.get(f"{base_url}{page_path}")
                assert page.status_code == 200
                assert "AgentForge" in page.text
                assert "A team of agents that has to show its evidence." in page.text
                assert page.headers["x-frame-options"] == "DENY"
                assert page.headers["x-content-type-options"] == "nosniff"
                assert "script-src 'self'" in page.headers["content-security-policy"]

            css = await client.get(f"{base_url}/dashboard/assets/dashboard.css")
            assert css.status_code == 200 and "--bg:" in css.text
            js = await client.get(f"{base_url}/dashboard/assets/dashboard.js")
            assert js.status_code == 200 and "/api/tasks" in js.text

            # 2. Overview returns aggregated status with zero raw secret leakage.
            ov = await client.get(f"{base_url}/api/overview")
            assert ov.status_code == 200
            ov_data = ov.json()
            assert "AIzaSyFakeKeyMustBeRedacted" not in json.dumps(ov_data)
            assert ov_data["health"]["status"] == "ready"
            assert ov_data["worker"]["enabled"] is True
            assert ov_data["provider"]["configured"] is True
            assert ov_data["queue_counts"]["total"] == 0

            # 3. CSRF & Host/Origin & opaque job isolation checks.
            assert (
                await client.post(
                    f"{base_url}/api/tasks",
                    content="prompt=hello",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            ).status_code == 415

            assert (
                await client.post(
                    f"{base_url}/api/tasks",
                    json={"prompt": "Cross site attack", "mode": "multi_agent"},
                    headers={"Sec-Fetch-Site": "cross-site"},
                )
            ).status_code == 403

            assert (
                await client.get(
                    f"{base_url}/api/overview",
                    headers={"Host": "evil.example.com"},
                )
            ).status_code == 421

            assert (
                await client.get(
                    f"{base_url}/api/overview",
                    headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example.com"},
                )
            ).status_code == 403

            assert (await client.get(f"{base_url}/api/tasks/bad!id/status")).status_code == 404
            assert (
                await client.get(f"{base_url}/api/tasks/nonexistent_id_123456/result")
            ).status_code == 404
            assert (await client.post(f"{base_url}/api/emergency_stop")).status_code == 404

            # Budget ceiling rejection (> default_job_budget_tokens=60000).
            over_budget = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Exceed cap test", "budget_tokens": 999999},
            )
            assert over_budget.status_code == 400

            # 4. Submit multi-agent & single-agent jobs and follow lifecycle end-to-end.
            ma_post = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Verify 20% gain from 100 to 120.", "mode": "multi_agent"},
            )
            assert ma_post.status_code == 201
            ma_id = ma_post.json()["job_id"]

            sa_post = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Verify 20% gain from 100 to 120.", "mode": "single_agent"},
            )
            assert sa_post.status_code == 201
            sa_id = sa_post.json()["job_id"]

            for jid in (ma_id, sa_id):
                for _ in range(80):
                    st_resp = await client.get(f"{base_url}/api/tasks/{jid}/status")
                    assert st_resp.status_code == 200
                    if st_resp.json()["is_terminal"]:
                        assert st_resp.json()["status"] == "COMPLETED"
                        break
                    await asyncio.sleep(0.05)
                else:
                    pytest.fail(f"Job {jid} did not complete in time")

            # Verify overview NEVER enumerates job IDs, while batch summary hydrates caller IDs.
            ov2_text = json.dumps((await client.get(f"{base_url}/api/overview")).json())
            assert ma_id not in ov2_text and sa_id not in ov2_text

            batch = await client.post(
                f"{base_url}/api/tasks/summaries",
                json={"job_ids": [ma_id, sa_id, "missing_job_id_123456"]},
            )
            assert batch.status_code == 200
            assert len(batch.json()["tasks"]) == 2

            # Verify 12-field result, trace, secret redaction, and comparison.
            res_resp = await client.get(f"{base_url}/api/tasks/{ma_id}/result")
            assert res_resp.status_code == 200
            res_json = res_resp.json()
            assert len(res_json["verified_findings"]) == 1
            assert "AIzaSyFakeKeyMustBeRedacted" not in json.dumps(res_json)
            assert "[REDACTED_SECRET]" in (res_json["final_answer"] or "")

            tr_resp = await client.get(f"{base_url}/api/tasks/{ma_id}/trace")
            assert tr_resp.status_code == 200
            assert len(tr_resp.json()["nodes"]) == 1
            assert len(tr_resp.json()["claim_revisions"]) == 1

            cmp_resp = await client.get(
                f"{base_url}/api/compare",
                params={"multi_agent_job_id": ma_id, "single_agent_job_id": sa_id},
            )
            assert cmp_resp.status_code == 200
            assert cmp_resp.json()["comparison_summary"]["verified_findings_delta"] == 1

            # 5. Operator EMERGENCY_STOP blocks dashboard submissions & RL enforces 429.
            eng = create_db_engine(db_url)
            sf = create_session_factory(eng)
            try:
                async with sf() as s:
                    await set_emergency_stop(
                        s, settings=settings, enabled=True, operator_id="ops", reason="audit"
                    )
            finally:
                await eng.dispose()

            blocked = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Should fail under stop", "mode": "multi_agent"},
            )
            assert blocked.status_code == 400

            statuses: list[int] = []
            for _ in range(45):
                statuses.append((await client.get(f"{base_url}/api/overview")).status_code)
            assert 429 in statuses
    finally:
        await _shutdown_server(server, serve_task, sock)


def test_ci_workflow_and_render_rate_limit_invariants() -> None:
    """Verify CI runs quality/docker checks cleanly with zero schedule pings."""
    ci_text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "schedule:" not in ci_text
    assert "ruff check ." in ci_text
    assert "mypy src tests" in ci_text
    assert "pytest -v" in ci_text
    assert "docker build" in ci_text

    render_text = (_REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "plan: free" in render_text
    assert "AGENTFORGE_RATE_LIMIT_REQUESTS_PER_WINDOW" in render_text

    lock_text = (_REPO_ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert 'pywin32==312 ; sys_platform == "win32"' in lock_text
