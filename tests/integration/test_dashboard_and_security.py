"""Integration and security tests for Stage 1 CI, Dashboard API/UI, and CSRF/isolation."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator, MutableMapping
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import uvicorn
from google.genai import errors as genai_errors
from pydantic import BaseModel

from agentforge.config import Settings
from agentforge.jobs.queue import JobQueueService
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.main import create_app
from agentforge.retrieval.ssrf import FetchedHttpDocument
from agentforge.retrieval.store import SourceStore
from agentforge.security.circuit_breaker import ProviderCircuitBreaker
from agentforge.security.operator import set_emergency_stop
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed
from agentforge.tools.registry import create_default_registry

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
        async with httpx.AsyncClient(timeout=15.0) as client:
            # 1. HTML + static assets served with strict security headers and CSP.
            for page_path in ("/", "/dashboard"):
                page = await client.get(f"{base_url}{page_path}")
                assert page.status_code == 200
                assert "AgentForge" in page.text
                assert "A team of agents that has to show its evidence." in page.text
                assert "milestone-badge" not in page.text
                assert "mobile-nav-toggle" not in page.text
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
            assert ov_data["worker"]["running"] is True
            assert ov_data["worker"]["status"] == "active"
            assert ov_data["provider"]["configured"] is True
            assert ov_data["provider"]["status"] == "configured"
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
            ov2_data = (await client.get(f"{base_url}/api/overview")).json()
            assert ov2_data["provider"]["status"] == "ready"
            ov2_text = json.dumps(ov2_data)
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

            ov3_data = (await client.get(f"{base_url}/api/overview")).json()
            assert ov3_data["health"]["status"] == "degraded"
            assert ov3_data["worker"]["status"] == "halted"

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


async def test_partial_task_retry_preserves_completed_branch_and_guards_duplicates_and_cooldown(
    tmp_path: Path,
) -> None:
    """Verify Improvement A: failure taxonomy, partial checkpoint retry, double-click & cooldown."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'retry_audit.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.03,
        max_claim_revisions=0,
        max_replans=0,
        max_job_recovery_attempts=2,
        gemini_max_retries=0,
        provider_circuit_breaker_failures=2,
        provider_circuit_breaker_cooldown_seconds=30.0,
        rate_limit_requests_per_window=200,
    )
    breaker = ProviderCircuitBreaker(failure_threshold=2, cooldown_seconds=30.0)
    call_counts = {"a_done": 0, "b_fail": 0, "c_dep": 0}
    fail_b_flag = {"active": True}

    async def _retry_invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        if "Auth failure probe" in req.prompt:
            raise genai_errors.APIError(
                401, {"error": {"message": "Invalid API key"}}, MagicMock()
            )
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Parallel + dependent DAG.",
                        "suggested_roles": ["Alpha", "Beta", "Gamma"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Run a_done and b_fail, then c_dep.",
                        "nodes": [
                            {
                                "node_id": "a_done",
                                "role_title": "Alpha Analyst",
                                "objective": "Compute 10 + 5.",
                                "system_prompt": "Compute cleanly.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["15"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "b_fail",
                                "role_title": "Beta Analyst",
                                "objective": "Compute 20 + 5.",
                                "system_prompt": "Compute cleanly.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["25"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "c_dep",
                                "role_title": "Gamma Reviewer",
                                "objective": "Summarize Beta result.",
                                "system_prompt": "Summarize cleanly.",
                                "allowed_tools": [],
                                "expected_claims": ["Summary"],
                                "depends_on": ["b_fail"],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                        ],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=25,
                total_tokens=40,
            )
        if sname == "SpecialistTurnDecision":
            if "node_id='a_done'" in req.prompt:
                call_counts["a_done"] += 1
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Alpha computed 15.",
                            "claims": [
                                {
                                    "claim_type": "COMPUTED",
                                    "claim_text": "10 + 5 equals 15.",
                                    "expression": "10 + 5",
                                }
                            ],
                            "evidence_gaps": [],
                        }
                    ),
                    prompt_tokens=10,
                    completion_tokens=15,
                    total_tokens=25,
                )
            if "node_id='b_fail'" in req.prompt:
                call_counts["b_fail"] += 1
                if fail_b_flag["active"]:
                    raise genai_errors.APIError(
                        503, {"error": {"message": "Upstream 503 unavailable"}}, MagicMock()
                    )
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Beta computed 25.",
                            "claims": [
                                {
                                    "claim_type": "COMPUTED",
                                    "claim_text": "20 + 5 equals 25.",
                                    "expression": "20 + 5",
                                }
                            ],
                            "evidence_gaps": [],
                        }
                    ),
                    prompt_tokens=10,
                    completion_tokens=15,
                    total_tokens=25,
                )
            if "node_id='c_dep'" in req.prompt:
                call_counts["c_dep"] += 1
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Gamma summarized Beta output.",
                            "claims": [
                                {
                                    "claim_type": "REASONED",
                                    "claim_text": "Beta output confirms 25.",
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
                text='{"conflicts":[]}', prompt_tokens=8, completion_tokens=5, total_tokens=13
            )
        return RawProviderReply(
            text=json.dumps({"executive_summary": "Synthesized report cleanly."}),
            prompt_tokens=10,
            completion_tokens=12,
            total_tokens=22,
        )

    provider = GeminiProvider(settings, circuit_breaker=breaker, invoker=_retry_invoker)
    app = create_app(settings, llm_provider=provider)
    base_url, _, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            post = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Run partial failure and retry test.", "mode": "multi_agent"},
            )
            assert post.status_code == 201
            jid = post.json()["job_id"]

            for _ in range(100):
                st = (await client.get(f"{base_url}/api/tasks/{jid}/status")).json()
                if st["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("Initial partial run did not reach terminal state")

            assert st["status"] == "PARTIAL"
            assert st["node_counts"]["completed"] == 1
            assert st["node_counts"]["failed"] == 1
            assert st["node_counts"]["cancelled"] == 1
            assert st["failure_summary"]["category"] == "provider_unavailable"
            assert "b_fail" in st["failure_summary"]["failed_stage"]
            assert st["retry_info"]["retry_status"] == "available"
            assert st["retry_info"]["can_retry"] is True
            assert st["retry_info"]["preserved_completed_nodes"] == 1
            assert set(st["retry_info"]["recoverable_nodes"]) == {"b_fail", "c_dep"}
            assert call_counts["a_done"] == 1

            # Verify open circuit breaker surfaces cooldown and blocks retry cleanly.
            await breaker.record_failure()
            await breaker.record_failure()
            assert breaker.is_open is True
            st_cool = (await client.get(f"{base_url}/api/tasks/{jid}/status")).json()
            assert st_cool["retry_info"]["retry_status"] == "cooldown"
            assert st_cool["retry_info"]["can_retry"] is False
            assert st_cool["retry_info"]["cooldown_remaining_seconds"] > 0.0
            blocked_cool = await client.post(f"{base_url}/api/tasks/{jid}/retry", json={})
            assert blocked_cool.status_code == 409

            # Close breaker and recover failed/cancelled branches ONLY.
            await breaker.record_success()
            fail_b_flag["active"] = False
            retry_r1, retry_r2 = await asyncio.gather(
                client.post(f"{base_url}/api/tasks/{jid}/retry", json={}),
                client.post(f"{base_url}/api/tasks/{jid}/retry", json={}),
            )
            codes = sorted([retry_r1.status_code, retry_r2.status_code])
            assert codes == [202, 409]
            winner = retry_r1 if retry_r1.status_code == 202 else retry_r2
            assert winner.json()["preserved_completed_nodes"] == 1
            assert set(winner.json()["recoverable_nodes"]) == {"b_fail", "c_dep"}

            for _ in range(100):
                st2 = (await client.get(f"{base_url}/api/tasks/{jid}/status")).json()
                if st2["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("Resumed task did not complete in time")

            assert st2["status"] == "COMPLETED"
            assert st2["node_counts"]["completed"] == 3
            assert st2["retry_info"]["retry_status"] == "not_needed"
            # Completed node a_done must NEVER be re-executed.
            assert call_counts["a_done"] == 1
            assert call_counts["b_fail"] == 2
            assert call_counts["c_dep"] == 1

            res2 = (await client.get(f"{base_url}/api/tasks/{jid}/result")).json()
            assert res2["is_partial"] is False
            assert len(res2["verified_findings"]) == 3

            # Permanent auth failure must report unavailable (cannot safely retry).
            perm_post = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Auth failure probe", "mode": "single_agent"},
            )
            assert perm_post.status_code == 201
            perm_id = perm_post.json()["job_id"]
            for _ in range(100):
                perm_st = (await client.get(f"{base_url}/api/tasks/{perm_id}/status")).json()
                if perm_st["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("Permanent auth probe did not terminate in time")

            assert perm_st["failure_summary"]["category"] == "permanent_config"
            assert perm_st["retry_info"]["retry_status"] == "unavailable"
            assert perm_st["retry_info"]["can_retry"] is False
            assert (
                await client.post(f"{base_url}/api/tasks/{perm_id}/retry", json={})
            ).status_code == 409
    finally:
        await _shutdown_server(server, serve_task, sock)


async def test_evidence_classification_and_demo_trace_controls(tmp_path: Path) -> None:
    """Verify Improvements B, C, and D: evidence distinctions, trace metadata, and demo UI."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'evidence_demo.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.03,
        max_claim_revisions=0,
        max_replans=0,
        rate_limit_requests_per_window=200,
    )
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    store = SourceStore(settings)
    registry = create_default_registry(settings=settings, source_store=store)
    queue = JobQueueService(settings)

    demo_prompt = (
        "An application has 10,000 daily active users and an average API response time of 250 ms. "
        "Its monthly infrastructure cost is $2,000. Evaluate its reliability and performance, "
        "calculate the impact of a 15% infrastructure cost reduction, and recommend measurable "
        "improvements. Clearly distinguish calculations from engineering recommendations and "
        "identify information that cannot be independently verified."
    )
    async with sf() as s:
        job, _ = await queue.enqueue_job(s, prompt=demo_prompt, mode="multi_agent")
        demo_job_id = job.id
        src = await store.save_fetched_document(
            s,
            job_id=demo_job_id,
            document=FetchedHttpDocument(
                final_url="https://docs.example.org/sla-reference",
                status_code=200,
                content_type="text/plain",
                encoding="utf-8",
                body_bytes=b"Reference SLA guide: p95 latency target under 200 ms.",
                text="Reference SLA guide: p95 latency target under 200 ms.",
                resolved_ip="93.184.216.34",
                redirect_count=0,
            ),
        )
        src_id = src.id
    await engine.dispose()

    async def _evidence_invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Cost math, source lookup, and recommendations.",
                        "suggested_roles": ["Cost Analyst", "Reliability Architect"],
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
                        "plan_summary": "Calculate 15% savings and assess engineering actions.",
                        "nodes": [
                            {
                                "node_id": "cost_calc",
                                "role_title": "Cost Analyst",
                                "objective": "Compute 15% of $2000.",
                                "system_prompt": "Use evaluate_math.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["$300 savings"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "arch_eval",
                                "role_title": "Reliability Architect",
                                "objective": "Cite SLA doc and give reasoned recommendation.",
                                "system_prompt": "Distinguish sourced vs reasoned.",
                                "allowed_tools": ["read_stored_source"],
                                "expected_claims": ["SLA citation", "Caching recommendation"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                        ],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=25,
                total_tokens=40,
            )
        if sname == "SpecialistTurnDecision":
            if "node_id='cost_calc'" in req.prompt:
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Computed 15% savings ($300/month).",
                            "claims": [
                                {
                                    "claim_type": "COMPUTED",
                                    "claim_text": (
                                        "A 15% reduction saves $300/month (new cost $1,700)."
                                    ),
                                    "expression": "2000 * 0.15",
                                }
                            ],
                            "evidence_gaps": ["Peak traffic concurrency is not provided."],
                        }
                    ),
                    prompt_tokens=10,
                    completion_tokens=15,
                    total_tokens=25,
                )
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Referenced SLA guide and proposed caching.",
                        "claims": [
                            {
                                "claim_type": "SOURCED",
                                "claim_text": (
                                    "Reference SLA guide specifies a p95 latency target "
                                    "under 200 ms."
                                ),
                                "source_ids": [src_id],
                            },
                            {
                                "claim_type": "REASONED",
                                "claim_text": (
                                    "Adding read-through caching can reduce repeat DB latency."
                                ),
                            },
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
                text='{"verdict":"VERIFIED","rationale":"Verified within scope and limitations."}',
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts":[]}', prompt_tokens=8, completion_tokens=5, total_tokens=13
            )
        return RawProviderReply(
            text=json.dumps(
                {"executive_summary": "Combined sourced, computed, and reasoned findings."}
            ),
            prompt_tokens=10,
            completion_tokens=12,
            total_tokens=22,
        )

    provider = GeminiProvider(settings, invoker=_evidence_invoker)
    app = create_app(settings, llm_provider=provider, registry=registry)
    base_url, _, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            # Verify dashboard UI includes Improvements B, C, and D controls.
            html = (await client.get(f"{base_url}/dashboard")).text
            assert "Try a Demo Task" in html
            assert "VERIFIED ≠ Externally Sourced" in html
            for ctrl_id in (
                "trace-search-input",
                "trace-filter-node-status",
                "trace-filter-claim-status",
                "trace-filter-event-type",
                "trace-filter-ledger-outcome",
                "trace-sec-nodes",
                "trace-sec-claims",
                "trace-sec-messages",
                "trace-sec-events",
                "trace-sec-ledger",
            ):
                assert ctrl_id in html
            js = (await client.get(f"{base_url}/dashboard/assets/dashboard.js")).text
            assert "10,000 daily active users" in js
            assert "/retry" in js

            # Poll pre-enqueued demo job to terminal state.
            for _ in range(100):
                st = (await client.get(f"{base_url}/api/tasks/{demo_job_id}/status")).json()
                if st["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("Demo job did not finish in time")

            res = (await client.get(f"{base_url}/api/tasks/{demo_job_id}/result")).json()
            assert set(res.keys()) == {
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
            by_type = {f["claim_type"]: f for f in res["verified_findings"]}
            assert set(by_type.keys()) == {"SOURCED", "COMPUTED", "REASONED"}
            assert by_type["SOURCED"]["verification_status"] == "VERIFIED"
            assert by_type["SOURCED"]["evidence_classification"] == "EXTERNAL_SOURCE"
            assert len(by_type["SOURCED"]["source_attributions"]) == 1
            assert (
                by_type["SOURCED"]["source_attributions"][0]["url"]
                == "https://docs.example.org/sla-reference"
            )
            assert by_type["COMPUTED"]["verification_status"] == "VERIFIED"
            assert by_type["COMPUTED"]["evidence_classification"] == "DETERMINISTIC_MATH"
            assert by_type["COMPUTED"]["expression"] == "2000 * 0.15"
            assert by_type["COMPUTED"]["deterministic_check_passed"] is True
            assert by_type["COMPUTED"]["source_attributions"] == []
            assert by_type["REASONED"]["verification_status"] == "VERIFIED"
            assert by_type["REASONED"]["evidence_classification"] == "LOGICAL_REASONING"
            assert by_type["REASONED"]["source_ids"] == []
            assert by_type["REASONED"]["source_attributions"] == []

            tr = (await client.get(f"{base_url}/api/tasks/{demo_job_id}/trace")).json()
            tr_claims = {c["claim_type"]: c for c in tr["claims"]}
            assert tr_claims["COMPUTED"]["evidence_classification"] == "DETERMINISTIC_MATH"
            assert tr_claims["REASONED"]["evidence_classification"] == "LOGICAL_REASONING"
            assert tr_claims["REASONED"]["source_ids"] == []
            assert all("evidence_classification" in r for r in tr["claim_revisions"])

            # Submit demo prompt via API to confirm normal queue/budget path works.
            sub = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": demo_prompt, "mode": "multi_agent"},
            )
            assert sub.status_code == 201
            assert sub.json()["status"] == "QUEUED"
    finally:
        await _shutdown_server(server, serve_task, sock)


async def test_agentforge_2_pipeline_sse_stream_assets_and_trace_enrichment(
    tmp_path: Path,
) -> None:
    """Verify AgentForge 2.0 light-theme shell, modular/3D assets, path guard, SSE, and trace."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'af2.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.04,
        max_claim_revisions=0,
        max_replans=0,
        rate_limit_requests_per_window=200,
    )
    app = create_app(settings, llm_provider=_build_mock_llm(settings))
    base_url, _, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            html = (await client.get(f"{base_url}/dashboard")).text
            assert 'style="' not in html
            for marker in (
                "Live 3D Orchestration Pipeline",
                "Agent Workspace",
                "Analytics &amp; Run Comparison",
                "pipeline-canvas-host",
                "chart-duration",
                "chart-evidence",
                "chart-tokens",
                "chart-compare",
            ):
                assert marker in html

            css = (await client.get(f"{base_url}/dashboard/assets/dashboard.css")).text
            assert "color-scheme: light;" in css
            assert "--bg: #f8fafc;" in css
            assert "--surface: #ffffff;" in css

            for asset_rel, expected_mime in (
                ("pipeline2d.js", "javascript"),
                ("pipeline3d.js", "javascript"),
                ("charts.js", "javascript"),
                ("favicon.svg", "image/svg+xml"),
                ("vendor/three.module.min.js", "javascript"),
                ("vendor/three.LICENSE", "text/plain"),
            ):
                res = await client.get(f"{base_url}/dashboard/assets/{asset_rel}")
                assert res.status_code == 200
                assert expected_mime in res.headers["content-type"].lower()
                assert res.headers["x-content-type-options"] == "nosniff"

            # Path traversal attempts must return 404.
            assert (
                await client.get(f"{base_url}/dashboard/assets/../task_service.py")
            ).status_code == 404
            assert (
                await client.get(f"{base_url}/dashboard/assets/../../.env")
            ).status_code == 404

            # SSE stream rejects malformed/unknown job IDs with 404 before streaming.
            assert (await client.get(f"{base_url}/api/tasks/bad!id/stream")).status_code == 404
            assert (
                await client.get(f"{base_url}/api/tasks/nonexistent_job_12345/stream")
            ).status_code == 404

            # Submit real multi-agent job and consume live SSE snapshot stream through completion.
            sub = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Compute 20% gain from 100 to 120 cleanly.", "mode": "multi_agent"},
            )
            assert sub.status_code == 201
            jid = sub.json()["job_id"]

            snapshots: list[dict[str, Any]] = []
            async with client.stream(
                "GET", f"{base_url}/api/tasks/{jid}/stream", timeout=15.0
            ) as stream_resp:
                assert stream_resp.status_code == 200
                assert "text/event-stream" in stream_resp.headers["content-type"].lower()
                assert stream_resp.headers["x-accel-buffering"] == "no"
                async for line in stream_resp.aiter_lines():
                    if line.startswith("data: "):
                        snap = json.loads(line[6:])
                        snapshots.append(snap)
                        if snap["status"]["is_terminal"]:
                            break

            assert len(snapshots) >= 1
            final_snap = snapshots[-1]
            assert final_snap["status"]["status"] == "COMPLETED"
            tr = final_snap["trace"]
            assert tr["is_terminal"] is True
            assert tr["plan_summary"]["complexity"] == "COMPLEX_MULTI_AGENT"
            assert tr["timings"]["elapsed_seconds"] is not None
            assert tr["budget"]["actual_tokens"] > 0
            assert len(tr["nodes"]) == 1
            node = tr["nodes"][0]
            assert node["node_id"] == "quant_1"
            assert node["objective"]
            assert node["allowed_tools"] == ["evaluate_math"]
            assert node["duration_seconds"] is not None
            assert all("event_id" in e for e in tr["events"])
            assert all("created_at" in row for row in tr["usage_ledger"])
    finally:
        await _shutdown_server(server, serve_task, sock)


async def test_sse_stream_concurrency_limit_and_slot_release(tmp_path: Path) -> None:
    """Verify SSE concurrency cap (429), independent client isolation, and reliable slot release."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'sse_limit.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.05,
        max_active_jobs=2,
        max_claim_revisions=0,
        max_replans=0,
        rate_limit_requests_per_window=200,
        max_concurrent_sse_streams=2,
    )
    release_gate = asyncio.Event()
    base_llm = _build_mock_llm(settings)

    async def _gated_invoker(
        req: LLMRequest, model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        await release_gate.wait()
        return await base_llm._invoker(req, model, schema)  # type: ignore[misc]

    app = create_app(settings, llm_provider=GeminiProvider(settings, invoker=_gated_invoker))
    base_url, _, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r1 = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Hold open for stream 1", "mode": "multi_agent"},
            )
            r2 = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Hold open for stream 2", "mode": "multi_agent"},
            )
            assert r1.status_code == 201 and r2.status_code == 201
            jid1, jid2 = r1.json()["job_id"], r2.json()["job_id"]

            limiter = app.state.dashboard_app.state.sse_limiter
            assert limiter.active_count == 0
            assert limiter.max_streams == 2

            # Invalid/missing job_id returns 404 without consuming an SSE slot.
            missing_resp = await client.get(f"{base_url}/api/tasks/nonexistent-job/stream")
            assert missing_resp.status_code == 404
            assert limiter.active_count == 0

            async def _read_first_snapshot(line_iter: Any) -> dict[str, Any]:
                async for line in line_iter:
                    if line.startswith("data: "):
                        return dict(json.loads(line[6:]))
                raise RuntimeError("Stream ended before initial snapshot")

            async with client.stream(
                "GET", f"{base_url}/api/tasks/{jid1}/stream", timeout=10.0
            ) as s1:
                assert s1.status_code == 200
                it1 = s1.aiter_lines()
                snap1 = await _read_first_snapshot(it1)
                assert snap1["status"]["job_id"] == jid1
                assert limiter.active_count == 1

                async with client.stream(
                    "GET", f"{base_url}/api/tasks/{jid2}/stream", timeout=10.0
                ) as s2:
                    assert s2.status_code == 200
                    it2 = s2.aiter_lines()
                    snap2 = await _read_first_snapshot(it2)
                    assert snap2["status"]["job_id"] == jid2
                    assert limiter.active_count == 2

                    # 3rd concurrent stream exceeds cap -> HTTP 429 JSON before SSE headers start.
                    over = await client.get(f"{base_url}/api/tasks/{jid1}/stream")
                    assert over.status_code == 429
                    assert over.headers["content-type"].startswith("application/json")
                    assert "concurrent" in over.json()["detail"].lower()
                    assert limiter.active_count == 2

                # Stream 2 exited & disconnected; slot freed while Stream 1 stays open.
                for _ in range(30):
                    if limiter.active_count == 1:
                        break
                    await asyncio.sleep(0.05)
                assert limiter.active_count == 1

                # Releasing gate completes job 1 -> Stream 1 receives terminal snapshot cleanly.
                release_gate.set()
                terminal_seen = False
                async for line in it1:
                    if line.startswith("data: "):
                        d = json.loads(line[6:])
                        if d["status"]["is_terminal"]:
                            terminal_seen = True
                            break
                assert terminal_seen is True

            for _ in range(30):
                if limiter.active_count == 0:
                    break
                await asyncio.sleep(0.05)
            assert limiter.active_count == 0

            # Slot is free again for new stream requests.
            async with client.stream(
                "GET", f"{base_url}/api/tasks/{jid2}/stream", timeout=10.0
            ) as s3:
                assert s3.status_code == 200
            assert limiter.active_count == 0
    finally:
        release_gate.set()
        await _shutdown_server(server, serve_task, sock)


async def test_sse_limiter_config_bounds_cancellation_and_exception_release(
    tmp_path: Path,
) -> None:
    """Verify Settings SSE limits and exact-once release on exceptions and cancellation."""
    from pydantic import ValidationError

    from agentforge.dashboard_api import _SlotGuardedStreamingResponse, _SSEConnectionLimiter

    assert Settings().max_concurrent_sse_streams == 8
    assert Settings(max_concurrent_sse_streams=1).max_concurrent_sse_streams == 1
    assert Settings(max_concurrent_sse_streams=128).max_concurrent_sse_streams == 128
    with pytest.raises(ValidationError):
        Settings(max_concurrent_sse_streams=0)
    with pytest.raises(ValidationError):
        Settings(max_concurrent_sse_streams=129)

    # Pre-first-yield disconnect/cancellation (before generator body runs) still releases once.
    limiter = _SSEConnectionLimiter(max_streams=2)
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is False
    released_flag = False

    def _release_once() -> None:
        nonlocal released_flag
        if not released_flag:
            released_flag = True
            limiter.release()

    async def _never_started_gen() -> AsyncIterator[str]:
        try:
            yield "data: {}\n\n"
        finally:
            _release_once()

    guarded = _SlotGuardedStreamingResponse(
        _never_started_gen(), on_cleanup=_release_once, media_type="text/event-stream"
    )

    async def _failing_send(_msg: MutableMapping[str, Any]) -> None:
        raise asyncio.CancelledError

    async def _dummy_receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    with pytest.raises(asyncio.CancelledError):
        await guarded(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            _dummy_receive,
            _failing_send,
        )
    # Only the cancelled stream's slot is released; the second active client remains untouched.
    assert limiter.active_count == 1
    _release_once()
    assert limiter.active_count == 1
    limiter.release()
    assert limiter.active_count == 0

    # Real app route also releases slot if task_service raises mid-stream after first snapshot.
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'sse_err.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        enable_background_worker=False,
        rate_limit_requests_per_window=200,
        max_concurrent_sse_streams=1,
    )
    app = create_app(settings, llm_provider=_build_mock_llm(settings))
    async with app.router.lifespan_context(app):
        dash_app = app.state.dashboard_app
        dash_limiter = dash_app.state.sse_limiter
        assert dash_limiter.max_streams == 1
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            created = await client.post(
                "/api/tasks",
                json={"prompt": "Mid-stream failure test", "mode": "single_agent"},
            )
            assert created.status_code == 201
            jid = created.json()["job_id"]

            # Patch TaskApplicationService.get_task_status on the 2nd call to raise mid-stream.
            from agentforge.task_service import TaskApplicationService

            orig_status = TaskApplicationService.get_task_status
            call_count = 0

            async def _boom_on_second(
                self: TaskApplicationService, job_id: str
            ) -> dict[str, Any]:
                nonlocal call_count
                call_count += 1
                if call_count >= 2:
                    raise RuntimeError("Simulated mid-stream failure")
                return await orig_status(self, job_id)

            TaskApplicationService.get_task_status = _boom_on_second  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="Simulated mid-stream failure"):
                    async with client.stream("GET", f"/api/tasks/{jid}/stream") as resp:
                        async for _ in resp.aiter_lines():
                            pass
            finally:
                TaskApplicationService.get_task_status = orig_status  # type: ignore[method-assign]

            assert dash_limiter.active_count == 0


async def test_hostile_xss_and_unsafe_url_payload_handling(tmp_path: Path) -> None:
    """Verify hostile HTML/script/javascript: URLs stay literal data and JS uses safe URL checks."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'xss_audit.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.04,
        max_claim_revisions=0,
        max_replans=0,
        rate_limit_requests_per_window=200,
    )
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    store = SourceStore(settings)
    registry = create_default_registry(settings=settings, source_store=store)
    queue = JobQueueService(settings)

    xss_prompt = '<img src=x onerror="window.__xss=1"> Analyze cost <script>window.__xss=2</script>'
    async with sf() as s:
        job, _ = await queue.enqueue_job(s, prompt=xss_prompt, mode="multi_agent")
        jid = job.id
        src = await store.save_fetched_document(
            s,
            job_id=jid,
            document=FetchedHttpDocument(
                final_url="https://docs.example.org/q?x=1",
                status_code=200,
                content_type="text/plain",
                encoding="utf-8",
                body_bytes=b"Trusted reference text.",
                text="Trusted reference text.",
                resolved_ip="93.184.216.34",
                redirect_count=0,
            ),
        )
        src_id = src.id
    await engine.dispose()

    async def _xss_invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "<svg onload='window.__xss=3'>",
                        "suggested_roles": ["<b>Sec Analyst</b>"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "<img src=x onerror=alert(1)>",
                        "nodes": [
                            {
                                "node_id": "xss_node",
                                "role_title": "<script>alert(1)</script>Analyst",
                                "objective": "<svg onload=alert(1)>",
                                "system_prompt": "Check safely.",
                                "allowed_tools": [],
                                "expected_claims": ["<b onclick=alert(1)>Claim</b>"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            }
                        ],
                    }
                ),
                prompt_tokens=12,
                completion_tokens=15,
                total_tokens=27,
            )
        if sname == "SpecialistTurnDecision":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "<img src=x onerror=window.__xss=4> Summary text",
                        "claims": [
                            {
                                "claim_type": "SOURCED",
                                "claim_text": (
                                    "<script>window.__xss=5</script> "
                                    "Reference text verified cleanly."
                                ),
                                "source_ids": [src_id],
                            }
                        ],
                        "evidence_gaps": ["<iframe src='javascript:alert(1)'>"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=12,
                total_tokens=22,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text='{"verdict":"VERIFIED","rationale":"<img src=x onerror=alert(9)> Checked"}',
                prompt_tokens=8,
                completion_tokens=8,
                total_tokens=16,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts":[]}', prompt_tokens=5, completion_tokens=5, total_tokens=10
            )
        return RawProviderReply(
            text=json.dumps({"executive_summary": "<script>alert(1)</script>Done"}),
            prompt_tokens=8,
            completion_tokens=8,
            total_tokens=16,
        )

    app = create_app(
        settings,
        llm_provider=GeminiProvider(settings, invoker=_xss_invoker),
        registry=registry,
    )
    base_url, _, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for _ in range(100):
                st = (await client.get(f"{base_url}/api/tasks/{jid}/status")).json()
                if st["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("XSS probe job did not finish")

            js_text = (await client.get(f"{base_url}/dashboard/assets/dashboard.js")).text
            assert "safeHttpUrl" in js_text
            assert "parsed.protocol === \"http:\"" in js_text
            assert ".insertAdjacentHTML" not in js_text
            assert ".outerHTML" not in js_text
            assert "document.write" not in js_text
            res = (await client.get(f"{base_url}/api/tasks/{jid}/result")).json()
            assert res["verified_findings"][0]["statement"].startswith("<script>")
    finally:
        await _shutdown_server(server, serve_task, sock)


async def test_partial_evidence_gaps_superseded_503_and_terminal_overview_refresh(
    tmp_path: Path,
) -> None:
    """Verify superseded 503s, gap-only PARTIAL retry gating, unresolved 503s, and UI refresh."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'gap_partial.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        worker_poll_interval_seconds=0.03,
        max_claim_revisions=0,
        max_replans=0,
        gemini_max_retries=1,
        gemini_retry_base_delay_seconds=0.01,
        rate_limit_requests_per_window=200,
    )
    synth_attempts = {"count": 0}

    async def _gap_partial_invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Single node with missing source gaps.",
                        "suggested_roles": ["Analyst"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Audit metrics and report gaps.",
                        "nodes": [
                            {
                                "node_id": "perf_1",
                                "role_title": "Performance Analyst",
                                "objective": "Compute 15% of 2000 and note missing telemetry.",
                                "system_prompt": "Compute and list missing inputs.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["300"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            }
                        ],
                    }
                ),
                prompt_tokens=12,
                completion_tokens=15,
                total_tokens=27,
            )
        if sname == "SpecialistTurnDecision":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Computed 300 savings; telemetry metrics missing.",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "15% of 2000 equals 300.",
                                "expression": "0.15 * 2000",
                            }
                        ],
                        "evidence_gaps": ["CPU utilization and historical uptime are unstated."],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=14,
                total_tokens=24,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text='{"verdict":"VERIFIED","rationale":"Deterministic math matches."}',
                prompt_tokens=8,
                completion_tokens=8,
                total_tokens=16,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts":[]}', prompt_tokens=5, completion_tokens=5, total_tokens=10
            )
        # Synthesis hits transient 503 once, then succeeds on retry.
        synth_attempts["count"] += 1
        if synth_attempts["count"] == 1:
            raise genai_errors.APIError(
                503, {"error": {"message": "High demand temporary 503"}}, MagicMock()
            )
        return RawProviderReply(
            text=json.dumps({"executive_summary": "Savings are 300; telemetry metrics missing."}),
            prompt_tokens=10,
            completion_tokens=12,
            total_tokens=22,
        )

    app = create_app(
        settings,
        llm_provider=GeminiProvider(settings, invoker=_gap_partial_invoker),
    )
    base_url, _, server, serve_task, sock = await _launch_server(app)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            sub = await client.post(
                f"{base_url}/api/tasks",
                json={"prompt": "Audit 15% reduction of 2000", "mode": "multi_agent"},
            )
            assert sub.status_code == 201
            jid = sub.json()["job_id"]

            st: dict[str, Any] = {}
            for _ in range(100):
                st = (await client.get(f"{base_url}/api/tasks/{jid}/status")).json()
                if st["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("Gap-partial job did not finish")

            # Superseded 503 + all branches COMPLETED + evidence gaps => PARTIAL, no retry offered.
            assert st["status"] == "PARTIAL"
            assert st["node_counts"]["completed"] == 1
            assert st["failure_summary"] is None
            assert st["retry_info"]["can_retry"] is False
            assert st["retry_info"]["retry_status"] == "not_needed"
            assert st["retry_info"]["preserved_completed_nodes"] == 1
            assert st["retry_info"]["recoverable_nodes"] == []
            assert "evidence gaps require additional input or sources" in st["retry_info"]["reason"]

            # Direct retry POST is rejected cleanly with 409 Conflict.
            retry_resp = await client.post(
                f"{base_url}/api/tasks/{jid}/retry",
                json={"reason": "Should not retry completed gap-only partial"},
            )
            assert retry_resp.status_code == 409

            # Overview reflects the latest SUCCEEDED retry call rather than the superseded 503.
            ov = (await client.get(f"{base_url}/api/overview")).json()
            assert ov["provider"]["last_outcome"] == "SUCCEEDED"
            assert ov["provider"]["status"] == "ready"

            # Verify dashboard.js refreshes overview on terminal transitions cleanly.
            js_text = (await client.get(f"{base_url}/dashboard/assets/dashboard.js")).text
            assert "refreshOverviewOnTerminal" in js_text
            assert "state.lastTerminalOverviewKey" in js_text
    finally:
        await _shutdown_server(server, serve_task, sock)

    # Also verify _build_failure_and_retry_summary directly for an unresolved 503 failure.
    from datetime import UTC, datetime, timedelta

    from agentforge.storage.enums import CallOutcome, FailureCategory, JobStatus, TaskNodeStatus
    from agentforge.storage.models import Job, ProviderUsageLedger, TaskNode
    from agentforge.task_service import _build_failure_and_retry_summary

    now = datetime.now(UTC)
    unresolved_job = Job(
        id="job_unresolved_503_test_12345678",
        mode="multi_agent",
        prompt="Test unresolved 503",
        status=JobStatus.PARTIAL.value,
        attempt_count=1,
        budget_tokens=60_000,
        budget_usd=0.5,
        reserved_tokens=0,
        actual_tokens=0,
        uncertain_tokens=0,
        reserved_cost_usd=0.0,
        actual_cost_usd=0.0,
        uncertain_cost_usd=0.0,
    )
    done_node = TaskNode(
        id="n1",
        job_id=unresolved_job.id,
        role_title="Alpha",
        spec_json={"logical_node_id": "n1"},
        depends_on_json=[],
        status=TaskNodeStatus.COMPLETED.value,
    )
    failed_node = TaskNode(
        id="n2",
        job_id=unresolved_job.id,
        role_title="Beta",
        spec_json={"logical_node_id": "n2"},
        depends_on_json=[],
        status=TaskNodeStatus.FAILED.value,
        output_summary="503 UNAVAILABLE",
    )
    unresolved_503 = ProviderUsageLedger(
        call_id="call_unresolved_503",
        job_id=unresolved_job.id,
        task_id="n2",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        request_hash="h1",
        outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE.value,
        error_category=FailureCategory.PROVIDER_UNAVAILABLE.value,
        error_message="503 UNAVAILABLE",
        created_at=now + timedelta(seconds=1),
    )
    failure_sum, retry_inf = _build_failure_and_retry_summary(
        job=unresolved_job,
        nodes=[done_node, failed_node],
        events=[],
        ledger=[unresolved_503],
        circuit_status={"is_open": False, "cooldown_remaining_seconds": 0.0},
        emergency_stop=False,
        settings=settings,
        secrets_list=[],
    )
    assert failure_sum is not None
    assert failure_sum["category"] == "provider_unavailable"
    assert failure_sum["provider_error_category"] == "PROVIDER_UNAVAILABLE"
    assert retry_inf["can_retry"] is True
    assert retry_inf["recoverable_nodes"] == ["n2"]


def test_unresolved_ledger_matching_requires_matching_task_id_and_request_hash() -> None:
    """Verify ledger recovery matching isolates distinct job-level and specialist operations."""
    from datetime import UTC, datetime, timedelta

    from agentforge.storage.enums import CallOutcome, FailureCategory, JobStatus, TaskNodeStatus
    from agentforge.storage.models import Job, ProviderUsageLedger, TaskNode
    from agentforge.task_service import _build_failure_and_retry_summary

    settings = Settings(env="test", host="127.0.0.1")
    now = datetime.now(UTC)

    def _make_job(job_id: str) -> Job:
        return Job(
            id=job_id,
            mode="multi_agent",
            prompt="Audit ledger matching",
            status=JobStatus.PARTIAL.value,
            attempt_count=1,
            budget_tokens=60_000,
            budget_usd=0.5,
            reserved_tokens=0,
            actual_tokens=0,
            uncertain_tokens=0,
            reserved_cost_usd=0.0,
            actual_cost_usd=0.0,
            uncertain_cost_usd=0.0,
        )

    def _done_node(job_id: str, node_id: str = "perf_1") -> TaskNode:
        return TaskNode(
            id=node_id,
            job_id=job_id,
            role_title="Analyst",
            spec_json={"logical_node_id": node_id},
            depends_on_json=[],
            status=TaskNodeStatus.COMPLETED.value,
        )

    def _row(
        *,
        call_id: str,
        job_id: str,
        task_id: str | None,
        request_hash: str,
        outcome: CallOutcome,
        offset_s: int,
        err_cat: FailureCategory | None = None,
        err_msg: str | None = None,
    ) -> ProviderUsageLedger:
        return ProviderUsageLedger(
            call_id=call_id,
            job_id=job_id,
            task_id=task_id,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            request_hash=request_hash,
            outcome=outcome.value,
            error_category=err_cat.value if err_cat else None,
            error_message=err_msg,
            created_at=now + timedelta(seconds=offset_s),
        )

    # Test A: Different job-level operations (task_id=None) must not mask each other.
    job_a = _make_job("job_match_test_a_1234567890")
    node_a = _done_node(job_a.id)
    fail_a = _row(
        call_id="call_a_fail",
        job_id=job_a.id,
        task_id=None,
        request_hash="hash_A",
        outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE,
        offset_s=1,
        err_cat=FailureCategory.PROVIDER_UNAVAILABLE,
        err_msg="503 UNAVAILABLE on replan",
    )
    ok_b = _row(
        call_id="call_b_ok",
        job_id=job_a.id,
        task_id=None,
        request_hash="hash_B",
        outcome=CallOutcome.SUCCEEDED,
        offset_s=2,
    )
    f_sum_a, r_inf_a = _build_failure_and_retry_summary(
        job=job_a,
        nodes=[node_a],
        events=[],
        ledger=[fail_a, ok_b],
        circuit_status={"is_open": False, "cooldown_remaining_seconds": 0.0},
        emergency_stop=False,
        settings=settings,
        secrets_list=[],
    )
    assert f_sum_a is not None
    assert f_sum_a["category"] == "provider_unavailable"
    assert "hash_A" not in f_sum_a["explanation"]
    assert "503 UNAVAILABLE on replan" in f_sum_a["explanation"]
    assert r_inf_a["can_retry"] is True

    # Test B: Genuine retry of the same job-level operation (same task_id=None & request_hash).
    job_b = _make_job("job_match_test_b_1234567890")
    node_b = _done_node(job_b.id)
    fail_b = _row(
        call_id="call_b_fail",
        job_id=job_b.id,
        task_id=None,
        request_hash="hash_A",
        outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE,
        offset_s=1,
        err_cat=FailureCategory.PROVIDER_UNAVAILABLE,
        err_msg="503 UNAVAILABLE transient",
    )
    ok_a_retry = _row(
        call_id="call_a_retry_ok",
        job_id=job_b.id,
        task_id=None,
        request_hash="hash_A",
        outcome=CallOutcome.SUCCEEDED,
        offset_s=2,
    )
    f_sum_b, r_inf_b = _build_failure_and_retry_summary(
        job=job_b,
        nodes=[node_b],
        events=[],
        ledger=[fail_b, ok_a_retry],
        circuit_status={"is_open": False, "cooldown_remaining_seconds": 0.0},
        emergency_stop=False,
        settings=settings,
        secrets_list=[],
    )
    assert f_sum_b is None
    assert r_inf_b["can_retry"] is False
    assert r_inf_b["retry_status"] == "not_needed"

    # Test C: Specialist task isolation — two distinct requests sharing the same specialist task_id.
    job_c = _make_job("job_match_test_c_1234567890")
    node_c = _done_node(job_c.id, node_id="spec_node_1")
    claim1_fail = _row(
        call_id="call_c1_fail",
        job_id=job_c.id,
        task_id="spec_node_1",
        request_hash="hash_claim_1",
        outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE,
        offset_s=1,
        err_cat=FailureCategory.PROVIDER_UNAVAILABLE,
        err_msg="503 UNAVAILABLE on claim 1",
    )
    claim2_ok = _row(
        call_id="call_c2_ok",
        job_id=job_c.id,
        task_id="spec_node_1",
        request_hash="hash_claim_2",
        outcome=CallOutcome.SUCCEEDED,
        offset_s=2,
    )
    f_sum_c, r_inf_c = _build_failure_and_retry_summary(
        job=job_c,
        nodes=[node_c],
        events=[],
        ledger=[claim1_fail, claim2_ok],
        circuit_status={"is_open": False, "cooldown_remaining_seconds": 0.0},
        emergency_stop=False,
        settings=settings,
        secrets_list=[],
    )
    assert f_sum_c is not None
    assert f_sum_c["category"] == "provider_unavailable"
    assert "503 UNAVAILABLE on claim 1" in f_sum_c["explanation"]
    assert r_inf_c["can_retry"] is True
