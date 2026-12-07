"""Integration and security tests for Stage 1 CI, Dashboard API/UI, and CSRF/isolation."""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import uvicorn
from google.genai import errors as genai_errors
from pydantic import BaseModel
from sqlalchemy import update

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
from agentforge.storage.enums import JobStatus
from agentforge.storage.models import Job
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
        async with httpx.AsyncClient() as client:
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
            async def _auth_fail_invoker(
                _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
            ) -> RawProviderReply:
                raise genai_errors.APIError(
                    401, {"error": {"message": "Invalid API key"}}, MagicMock()
                )

            eng = create_db_engine(db_url)
            sf = create_session_factory(eng)
            try:
                perm_prov = GeminiProvider(settings, invoker=_auth_fail_invoker)
                async with sf() as s:
                    perm_job, _ = await JobQueueService(settings).enqueue_job(
                        s, prompt="Auth failure probe", mode="single_agent"
                    )
                    perm_id = perm_job.id
                try:
                    async with sf() as s:
                        await perm_prov.complete_text(
                            s,
                            job_id=perm_id,
                            task_id=None,
                            request=LLMRequest(prompt="hi"),
                        )
                except Exception:
                    pass
                async with sf() as s:
                    await s.execute(
                        update(Job)
                        .where(Job.id == perm_id)
                        .values(status=JobStatus.FAILED.value, error_message="Invalid API key")
                    )
                    await s.commit()
            finally:
                await eng.dispose()

            perm_st = (await client.get(f"{base_url}/api/tasks/{perm_id}/status")).json()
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
        async with httpx.AsyncClient() as client:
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
