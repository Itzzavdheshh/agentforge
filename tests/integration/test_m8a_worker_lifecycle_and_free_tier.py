"""Integration tests for M8A worker lifecycle, Render Free limits, and zero-cost guards."""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from google.genai import errors as genai_errors
from mcp.client.client import Client
from pydantic import BaseModel, SecretStr
from sqlalchemy import select

from agentforge.config import Settings
from agentforge.jobs.queue import JobQueueService
from agentforge.jobs.runner import BackgroundJobDispatcher
from agentforge.llm.base import LLMRequest, ProviderCallError
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.main import create_app
from agentforge.storage.db import (
    create_db_engine,
    create_session_factory,
    ensure_schema_and_seed,
)
from agentforge.storage.enums import CallOutcome, FailureCategory, JobStatus
from agentforge.storage.models import Job, JobEvent, ProviderUsageLedger


def _make_mock_invoker(
    *,
    planning_calls: list[str] | None = None,
    block_specialist_event: asyncio.Event | None = None,
    entered_specialist_event: asyncio.Event | None = None,
) -> Any:
    async def _mock_invoker(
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
                        "rationale": "Multi-stage lifecycle test.",
                        "suggested_roles": ["Research Analyst"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "_LeadPlanResponse":
            if planning_calls is not None:
                planning_calls.append("plan")
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Execute single checkpointed research branch.",
                        "nodes": [
                            {
                                "node_id": "branch_1",
                                "role_title": "Research Analyst",
                                "objective": "Produce verified calculation output.",
                                "system_prompt": "Be concise and grounded.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["Computed output equals 100"],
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
            if entered_specialist_event is not None:
                entered_specialist_event.set()
            if block_specialist_event is not None:
                await block_specialist_event.wait()
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Single agent finished cleanly.",
                        "claims": [{"claim_type": "REASONED", "claim_text": "Value is 100."}],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=15,
                total_tokens=25,
            )
        if sname == "SpecialistTurnDecision":
            if entered_specialist_event is not None:
                entered_specialist_event.set()
            if block_specialist_event is not None:
                await block_specialist_event.wait()
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Computed exact figure 100.",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "25% of 400 equals 100.",
                                "expression": "0.25 * 400",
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
                text=json.dumps({"verdict": "VERIFIED", "rationale": "Deterministic math passes."}),
                prompt_tokens=8,
                completion_tokens=8,
                total_tokens=16,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts": []}',
                prompt_tokens=6,
                completion_tokens=6,
                total_tokens=12,
            )
        return RawProviderReply(
            text=json.dumps({"executive_summary": "Verified final answer: 100."}),
            prompt_tokens=10,
            completion_tokens=12,
            total_tokens=22,
        )

    return _mock_invoker


async def _start_uvicorn(
    app: Any,
) -> tuple[str, uvicorn.Server, asyncio.Task[None], socket.socket]:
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
            raise RuntimeError("Uvicorn server failed to start in time")
    return base_url, server, serve_task, sock


async def _stop_uvicorn(
    server: uvicorn.Server, serve_task: asyncio.Task[None], sock: socket.socket
) -> None:
    server.should_exit = True
    await serve_task
    sock.close()


def _extract_tool_json(tool_res: Any) -> dict[str, Any]:
    if tool_res.structured_content is not None:
        return dict(tool_res.structured_content)
    return dict(json.loads(tool_res.content[0].text))


async def test_dispatcher_periodic_orphan_recovery_after_fast_restart(
    tmp_path: Path,
) -> None:
    """Fast restart (< lease) recovers via _dispatch_loop periodic scan without stranding."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'fast_restart.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        worker_lease_seconds=2,
        worker_heartbeat_seconds=0.4,
        worker_poll_interval_seconds=0.05,
        max_job_recovery_attempts=2,
        max_claim_revisions=0,
        max_replans=0,
        global_24h_budget_tokens=200_000,
    )
    queue = JobQueueService(settings)

    entered_specialist = asyncio.Event()
    hang_forever = asyncio.Event()
    planning_calls: list[str] = []

    provider_1 = GeminiProvider(
        settings,
        invoker=_make_mock_invoker(
            planning_calls=planning_calls,
            block_specialist_event=hang_forever,
            entered_specialist_event=entered_specialist,
        ),
    )
    dispatcher_1 = BackgroundJobDispatcher(settings=settings, session_factory=sf, llm=provider_1)

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Fast restart durability test")

        await dispatcher_1.start()
        await asyncio.wait_for(entered_specialist.wait(), timeout=5.0)
        # Simulate abrupt process stop / SIGTERM while lease still has ~0.9s remaining.
        await dispatcher_1.stop()

        async with sf() as s:
            mid = await s.get(Job, job.id)
            assert mid is not None
            assert mid.status == JobStatus.EXECUTING.value
            assert mid.attempt_count == 1

        # Restart IMMEDIATELY before lease expires; start() alone finds 0 expired leases,
        # so recovery MUST occur via the new periodic scan inside _dispatch_loop().
        provider_2 = GeminiProvider(
            settings,
            invoker=_make_mock_invoker(planning_calls=planning_calls),
        )
        dispatcher_2 = BackgroundJobDispatcher(
            settings=settings, session_factory=sf, llm=provider_2
        )
        await dispatcher_2.start()
        try:
            final_job: Job | None = None
            for _ in range(100):
                async with sf() as s:
                    cur = await s.get(Job, job.id)
                    if cur is not None and cur.status in (
                        JobStatus.COMPLETED.value,
                        JobStatus.PARTIAL.value,
                        JobStatus.FAILED.value,
                        JobStatus.INTERRUPTED.value,
                    ):
                        final_job = cur
                        break
                await asyncio.sleep(0.05)
            else:
                pytest.fail(
                    "Fast-restarted dispatcher stranded job in EXECUTING instead of recovering"
                )

            assert final_job is not None
            # Interrupted in-flight LLM call is marked UNCERTAIN_OUTCOME and noted in gaps,
            # while recovered branch finishes verification cleanly -> COMPLETED.
            assert final_job.status == JobStatus.COMPLETED.value
            assert final_job.attempt_count == 2
            gaps = final_job.missing_gaps_json or []
            assert any("billing-uncertain provider call(s)" in g for g in gaps)
            # PIPELINE_PLAN_CHECKPOINT was reused cleanly (no duplicate planning).
            assert len(planning_calls) == 1

            async with sf() as s:
                events = (
                    await s.execute(select(JobEvent).where(JobEvent.job_id == job.id))
                ).scalars().all()
                assert any(e.event_type == "ORPHAN_RECOVERY_REQUEUED" for e in events)
                ledger = (
                    await s.execute(
                        select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == job.id)
                    )
                ).scalars().all()
                assert any(r.outcome == CallOutcome.UNCERTAIN_OUTCOME.value for r in ledger)
        finally:
            await dispatcher_2.stop()
    finally:
        await engine.dispose()


async def test_render_free_sleep_halts_work_and_hits_interrupted_on_recovery_cap(
    tmp_path: Path,
) -> None:
    """Render Free spin-down halts background work and recovery cap hits INTERRUPTED cleanly."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'render_sleep.db').as_posix()}"
    base_kwargs: dict[str, Any] = {
        "env": "test",
        "host": "127.0.0.1",
        "database_url": db_url,
        "worker_lease_seconds": 2,
        "worker_heartbeat_seconds": 0.4,
        "worker_poll_interval_seconds": 0.05,
        "max_job_recovery_attempts": 2,
        "max_claim_revisions": 0,
        "max_replans": 0,
        "global_24h_budget_tokens": 200_000,
    }

    # Instance 1: client submits job via /mcp and disconnects cleanly; instance sleeps mid-task.
    entered_1 = asyncio.Event()
    hang_1 = asyncio.Event()
    s1 = Settings(**base_kwargs)
    p1 = GeminiProvider(
        s1,
        invoker=_make_mock_invoker(
            block_specialist_event=hang_1,
            entered_specialist_event=entered_1,
        ),
    )
    app1 = create_app(s1, llm_provider=p1)
    url1, srv1, task1, sock1 = await _start_uvicorn(app1)
    try:
        async with Client(f"{url1}/mcp", mode="auto") as client:
            res = await client.call_tool("run_task", {"prompt": "Render free sleep scenario test"})
            assert res.is_error is False
            job_id = _extract_tool_json(res)["job_id"]
        # Client is now completely disconnected; worker continues autonomously until sleep.
        await asyncio.wait_for(entered_1.wait(), timeout=5.0)
    finally:
        await _stop_uvicorn(srv1, task1, sock1)

    # Sleep window with ZERO inbound traffic and ZERO running container (> 2s lease).
    await asyncio.sleep(2.2)
    eng_check = create_db_engine(db_url)
    try:
        sf_check = create_session_factory(eng_check)
        async with sf_check() as sess:
            asleep_job = await sess.get(Job, job_id)
            assert asleep_job is not None
            assert asleep_job.status == JobStatus.EXECUTING.value
            assert asleep_job.completed_at is None
            events_while_asleep = (
                await sess.execute(select(JobEvent).where(JobEvent.job_id == job_id))
            ).scalars().all()
            assert not any(
                e.event_type.startswith("ORPHAN_RECOVERY_") for e in events_while_asleep
            )
    finally:
        await eng_check.dispose()

    # Instance 2 wakes on later traffic, recovers attempt 1 -> 2, then sleeps again mid-task.
    entered_2 = asyncio.Event()
    hang_2 = asyncio.Event()
    s2 = Settings(**base_kwargs)
    p2 = GeminiProvider(
        s2,
        invoker=_make_mock_invoker(
            block_specialist_event=hang_2,
            entered_specialist_event=entered_2,
        ),
    )
    app2 = create_app(s2, llm_provider=p2)
    _, srv2, task2, sock2 = await _start_uvicorn(app2)
    try:
        await asyncio.wait_for(entered_2.wait(), timeout=5.0)
    finally:
        await _stop_uvicorn(srv2, task2, sock2)

    await asyncio.sleep(2.2)

    # Instance 3 wakes when client later queries status/result; attempt_count == 2 -> INTERRUPTED.
    s3 = Settings(**base_kwargs)
    p3 = GeminiProvider(s3, invoker=_make_mock_invoker())
    app3 = create_app(s3, llm_provider=p3)
    url3, srv3, task3, sock3 = await _start_uvicorn(app3)
    try:
        async with Client(f"{url3}/mcp", mode="auto") as client:
            st_data = _extract_tool_json(
                await client.call_tool("get_task_status", {"job_id": job_id})
            )
            assert st_data["status"] == JobStatus.INTERRUPTED.value
            assert st_data["is_terminal"] is True

            res_data = _extract_tool_json(
                await client.call_tool("get_task_result", {"job_id": job_id})
            )
            assert res_data["status"] == JobStatus.INTERRUPTED.value
            assert any("Worker lease expired" in gap for gap in res_data["missing_gaps"])
    finally:
        await _stop_uvicorn(srv3, task3, sock3)


async def test_single_agent_uncheckpointed_orphan_transitions_to_interrupted(
    tmp_path: Path,
) -> None:
    """SingleAgentBaseline has no node checkpoints; orphan recovery must stop as INTERRUPTED."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'single_orphan.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        worker_lease_seconds=2,
        worker_heartbeat_seconds=0.4,
        worker_poll_interval_seconds=0.05,
        global_24h_budget_tokens=200_000,
    )
    queue = JobQueueService(settings)
    entered_single = asyncio.Event()
    hang_single = asyncio.Event()
    provider_1 = GeminiProvider(
        settings,
        invoker=_make_mock_invoker(
            block_specialist_event=hang_single,
            entered_specialist_event=entered_single,
        ),
    )
    dispatcher_1 = BackgroundJobDispatcher(settings=settings, session_factory=sf, llm=provider_1)

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(
                s, prompt="Single agent crash check", mode="single_agent"
            )
        await dispatcher_1.start()
        await asyncio.wait_for(entered_single.wait(), timeout=5.0)
        await dispatcher_1.stop()

        await asyncio.sleep(2.2)
        async with sf() as s:
            recovered = await queue.recover_orphaned_jobs(s)
            assert len(recovered) == 1
            assert recovered[0]["new_status"] == JobStatus.INTERRUPTED.value
            refreshed = await s.get(Job, job.id)
            assert refreshed is not None
            assert refreshed.status == JobStatus.INTERRUPTED.value
    finally:
        await engine.dispose()


async def test_gemini_free_tier_429_exhaustion_releases_ledger_and_has_no_paid_tools(
    tmp_path: Path,
) -> None:
    """Verify 429 quota exhaustion releases reservations without fallback & disables paid tools."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'gemini_quota.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        gemini_api_key=SecretStr("AIzaFakeTestKeyOnlyForUnitCheck"),
        gemini_max_retries=1,
        gemini_retry_base_delay_seconds=0.01,
        global_24h_budget_tokens=50_000,
    )
    queue = JobQueueService(settings)

    class _FakeResponse:
        headers: dict[str, str] = {"Retry-After": "0.01"}

    invocations = 0

    async def _always_429(
        _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
    ) -> RawProviderReply:
        nonlocal invocations
        invocations += 1
        raise genai_errors.APIError(
            429,
            {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
            _FakeResponse(),
        )

    async def _noop_sleep(_sec: float) -> None:
        return None

    provider = GeminiProvider(settings, invoker=_always_429, sleep_fn=_noop_sleep)

    try:
        async with sf() as s:
            j_quota, _ = await queue.enqueue_job(s, prompt="Quota exhaustion test")
            with pytest.raises(ProviderCallError) as exc_info:
                await provider.complete_text(
                    s,
                    job_id=j_quota.id,
                    task_id=None,
                    request=LLMRequest(prompt="Check free tier limit", max_output_tokens=64),
                )

            assert exc_info.value.outcome == CallOutcome.RATE_LIMITED
            assert exc_info.value.category == FailureCategory.RATE_LIMIT
            # Must not fall back to another model/provider after 1 + gemini_max_retries attempts.
            assert invocations == 2

            rows = (
                await s.execute(
                    select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == j_quota.id)
                )
            ).scalars().all()
            assert len(rows) == 2
            assert all(r.outcome == CallOutcome.RATE_LIMITED.value for r in rows)
            assert all(r.reserved_tokens == 0 and r.actual_tokens == 0 for r in rows)
            assert all(r.uncertain_tokens == 0 and r.actual_cost_usd == 0.0 for r in rows)

        # Verify _default_invoke sends zero grounding/url_context tools & attempts=1.
        captured_configs: list[tuple[str, Any]] = []

        class _FakeModels:
            async def generate_content(
                self, *, model: str, contents: str, config: Any
            ) -> Any:
                captured_configs.append((model, config))

                class _Usage:
                    prompt_token_count = 5
                    candidates_token_count = 3
                    total_token_count = 8

                class _Resp:
                    usage_metadata = _Usage()
                    text = "ok"

                return _Resp()

        class _FakeAio:
            models = _FakeModels()

        class _FakeClient:
            aio = _FakeAio()

        inspected_provider = GeminiProvider(settings)
        inspected_provider._client = _FakeClient()  # type: ignore[assignment]
        reply = await inspected_provider._default_invoke(
            LLMRequest(prompt="Verify config", max_output_tokens=32),
            settings.gemini_model,
            None,
        )
        assert reply.total_tokens == 8
        assert len(captured_configs) == 1
        sent_model, sent_config = captured_configs[0]
        assert sent_model == "gemini-3.5-flash-lite"
        assert getattr(sent_config, "tools", None) is None
    finally:
        await engine.dispose()


async def test_mcp_anonymous_caller_budget_caps_prevent_single_job_quota_exhaustion(
    tmp_path: Path,
) -> None:
    """Verify public unauthenticated callers cannot override per-job budget past default ceiling."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'mcp_budget_cap.db').as_posix()}"
    settings = Settings(
        env="test",
        host="127.0.0.1",
        database_url=db_url,
        enable_background_worker=False,
        default_job_budget_tokens=60_000,
        default_job_budget_usd=0.50,
        global_24h_budget_tokens=500_000,
        global_24h_budget_usd=5.00,
    )
    app = create_app(settings)
    base_url, srv, serve_task, sock = await _start_uvicorn(app)
    try:
        async with Client(f"{base_url}/mcp", mode="auto") as client:
            too_many_tokens = await client.call_tool(
                "run_task",
                {"prompt": "Attempt excessive token override", "budget_tokens": 500_000},
            )
            assert too_many_tokens.is_error is True

            too_much_usd = await client.call_tool(
                "run_single_agent",
                {"prompt": "Attempt excessive USD override", "budget_usd": 5.0},
            )
            assert too_much_usd.is_error is True

            bounded_ok = await client.call_tool(
                "run_task",
                {
                    "prompt": "Smaller caller budget within default limit",
                    "budget_tokens": 5_000,
                    "budget_usd": 0.05,
                },
            )
            assert bounded_ok.is_error is False
            receipt = _extract_tool_json(bounded_ok)
            assert receipt["status"] == JobStatus.QUEUED.value
    finally:
        await _stop_uvicorn(srv, serve_task, sock)
