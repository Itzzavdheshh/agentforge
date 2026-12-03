"""Integration, multi-stage crash-recovery, PARTIAL synthesis, and live M6 tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import select, update

from agentforge.config import Settings
from agentforge.jobs.budget import BudgetReservationService
from agentforge.jobs.queue import JobQueueService
from agentforge.jobs.worker import DurableWorker
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.orchestration.checkpoints import load_checkpoint_state
from agentforge.orchestration.pipeline import ResearchPipeline
from agentforge.retrieval.ssrf import FetchedHttpDocument
from agentforge.retrieval.store import SourceStore
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed
from agentforge.storage.enums import CallOutcome, ClaimStatus, JobStatus, TaskNodeStatus
from agentforge.storage.models import Claim, Job, JobEvent, ProviderUsageLedger, TaskNode
from agentforge.tools.registry import create_default_registry


class _SimulatedCrash(BaseException):
    """Non-Exception crash simulating abrupt worker death mid-execution."""


async def test_end_to_end_pipeline_completed_and_excludes_removed_claims(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'm6_completed.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_claim_revisions=0,
        max_replans=0,
        global_24h_budget_tokens=150_000,
    )
    queue = JobQueueService(settings)
    store = SourceStore(settings)
    registry = create_default_registry(settings=settings, source_store=store)

    async with sf() as s:
        job, _ = await queue.enqueue_job(s, prompt="Evaluate solar growth and 25% revenue delta.")
        job_id = job.id
        src = await store.save_fetched_document(
            s,
            job_id=job_id,
            document=FetchedHttpDocument(
                final_url="https://energy.example.org/2025",
                status_code=200,
                content_type="text/plain",
                encoding="utf-8",
                body_bytes=b"Official grid report: solar capacity expanded 29% in 2025.",
                text="Official grid report: solar capacity expanded 29% in 2025.",
                resolved_ip="93.184.216.34",
                redirect_count=0,
            ),
        )
        src_id = src.id

    async def _llm_complete(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Research plus quantitative computation.",
                        "suggested_roles": ["Researcher", "Quant Analyst"],
                    }
                ),
                prompt_tokens=20,
                completion_tokens=20,
                total_tokens=40,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Run researcher then quant analyst.",
                        "nodes": [
                            {
                                "node_id": "research_node",
                                "role_title": "Energy Researcher",
                                "objective": "Extract verified solar capacity percentage.",
                                "system_prompt": "Report verified solar stats.",
                                "allowed_tools": [],
                                "expected_claims": ["Sourced capacity claim"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "quant_node",
                                "role_title": "Quant Analyst",
                                "objective": "Compute revenue percentage gain.",
                                "system_prompt": "Compute percentage deltas accurately.",
                                "allowed_tools": ["evaluate_math"],
                                "expected_claims": ["Computed gain"],
                                "depends_on": ["research_node"],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                        ],
                    }
                ),
                prompt_tokens=25,
                completion_tokens=45,
                total_tokens=70,
            )
        if sname == "SpecialistTurnDecision":
            if "node_id='research_node'" in req.prompt:
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Solar capacity expanded 29% per grid report.",
                            "claims": [
                                {
                                    "claim_type": "SOURCED",
                                    "claim_text": "Solar capacity expanded 29% in 2025.",
                                    "source_ids": [src_id],
                                }
                            ],
                            "evidence_gaps": [],
                        }
                    ),
                    prompt_tokens=20,
                    completion_tokens=30,
                    total_tokens=50,
                )
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Revenue rose 25%; plus one erroneous 999 outlier.",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "Revenue gain equals 25%.",
                                "expression": "(125 - 100) / 100 * 100",
                            },
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "Impossible bogus delta is 999%.",
                                "expression": "100 / 4",
                            },
                        ],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=20,
                completion_tokens=35,
                total_tokens=55,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "verdict": "VERIFIED",
                        "rationale": "Explicitly supported by cited evidence or AST math.",
                    }
                ),
                prompt_tokens=15,
                completion_tokens=15,
                total_tokens=30,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts": []}',
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        # _SynthesisDraft: confirm REMOVED 999% claim never leaked into prompt!
        assert "999%" not in req.prompt
        return RawProviderReply(
            text=json.dumps(
                {
                    "executive_summary": (
                        "Verified analysis confirms solar capacity grew 29% and revenue gain "
                        "equals 25% based on audited evidence."
                    )
                }
            ),
            prompt_tokens=20,
            completion_tokens=25,
            total_tokens=45,
        )

    provider = GeminiProvider(settings, invoker=_llm_complete)
    pipeline = ResearchPipeline(
        settings=settings, session_factory=sf, llm=provider, registry=registry, source_store=store
    )
    worker = DurableWorker(
        worker_id="wrk_m6_ok",
        session_factory=sf,
        settings=settings,
        handler=pipeline.as_worker_handler(),
        initial_status=JobStatus.PLANNING,
    )

    try:
        processed = await worker.process_one_job()
        assert processed == job_id

        async with sf() as s:
            row = await s.get(Job, job_id)
            assert row is not None
            assert row.status == JobStatus.COMPLETED.value
            assert row.final_answer is not None
            assert "29%" in row.final_answer
            assert "999%" not in row.final_answer
            assert src_id in row.final_answer

            claims = (
                await s.execute(select(Claim).where(Claim.job_id == job_id))
            ).scalars().all()
            statuses = {c.claim_text: c.status for c in claims}
            assert statuses["Solar capacity expanded 29% in 2025."] == ClaimStatus.VERIFIED.value
            assert statuses["Revenue gain equals 25%."] == ClaimStatus.VERIFIED.value
            assert statuses["Impossible bogus delta is 999%."] == ClaimStatus.REMOVED.value

            events = (
                await s.execute(select(JobEvent).where(JobEvent.job_id == job_id))
            ).scalars().all()
            etypes = {e.event_type for e in events}
            for expected in (
                "STAGE_PLANNING",
                "PIPELINE_PLAN_CHECKPOINT",
                "STAGE_EXECUTING",
                "STAGE_VERIFYING",
                "PIPELINE_VERIFICATION_CHECKPOINT",
                "STAGE_SYNTHESIZING",
                "PIPELINE_SYNTHESIS_CHECKPOINT",
                "STAGE_COMPLETED",
            ):
                assert expected in etypes

        ckpt = await load_checkpoint_state(sf, job_id=job_id)
        assert ckpt.synthesis_result is not None
        assert ckpt.synthesis_result.status == "COMPLETED"
        assert ckpt.synthesis_result.removed_claims_count == 1
        assert len(ckpt.synthesis_result.verified_findings) == 2
        assert len(ckpt.synthesis_result.evidence_sources) == 1
    finally:
        await engine.dispose()


async def test_partial_branch_failure_produces_partial_synthesis(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'm6_partial.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_claim_revisions=0,
        max_replans=0,
        global_24h_budget_tokens=150_000,
    )
    queue = JobQueueService(settings)
    store = SourceStore(settings)
    registry = create_default_registry(settings=settings, source_store=store)

    async with sf() as s:
        job, _ = await queue.enqueue_job(s, prompt="Compare Region A and Region B")
        job_id = job.id

    async def _partial_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Two parallel branches.",
                        "suggested_roles": ["Branch OK", "Branch Boom"],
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
                        "plan_summary": "Two independent regional branches.",
                        "nodes": [
                            {
                                "node_id": "branch_ok",
                                "role_title": "Region A Analyst",
                                "objective": "Compute Region A metric.",
                                "system_prompt": "Compute Region A.",
                                "allowed_tools": [],
                                "expected_claims": ["Region A sum"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "branch_boom",
                                "role_title": "Region B Analyst",
                                "objective": "Gather Region B metric.",
                                "system_prompt": "Gather Region B.",
                                "allowed_tools": [],
                                "expected_claims": ["Region B sum"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                        ],
                    }
                ),
                prompt_tokens=20,
                completion_tokens=35,
                total_tokens=55,
            )
        if sname == "SpecialistTurnDecision":
            if "node_id='branch_boom'" in req.prompt:
                raise RuntimeError("Upstream Region B data feed unreachable.")
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Region A baseline doubled from 50 to 100 (100% gain).",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "Region A gain equals 100%.",
                                "expression": "(100 - 50) / 50 * 100",
                            }
                        ],
                        "evidence_gaps": [],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=25,
                total_tokens=40,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text=json.dumps({"verdict": "VERIFIED", "rationale": "Verified 100% calculation."}),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        return RawProviderReply(
            text=json.dumps(
                {
                    "executive_summary": (
                        "PARTIAL report: Region A achieved 100% gain, whereas Region B failed "
                        "to complete due to unreachable feed."
                    )
                }
            ),
            prompt_tokens=15,
            completion_tokens=20,
            total_tokens=35,
        )

    provider = GeminiProvider(settings, invoker=_partial_llm)
    pipeline = ResearchPipeline(
        settings=settings, session_factory=sf, llm=provider, registry=registry, source_store=store
    )
    worker = DurableWorker(
        worker_id="wrk_partial",
        session_factory=sf,
        settings=settings,
        handler=pipeline.as_worker_handler(),
        initial_status=JobStatus.PLANNING,
    )

    try:
        assert await worker.process_one_job() == job_id
        async with sf() as s:
            row = await s.get(Job, job_id)
            assert row is not None
            assert row.status == JobStatus.PARTIAL.value
            assert row.final_answer is not None
            assert "100%" in row.final_answer
            assert "branch_boom" in row.final_answer
            assert row.missing_gaps_json is not None
            assert any("branch_boom" in str(g) for g in row.missing_gaps_json)
    finally:
        await engine.dispose()


async def test_mid_stage_crashes_resume_without_reexecuting_completed_work(
    tmp_path: Path,
) -> None:
    """Prove crashes during EXECUTING and VERIFYING preserve billing & skip finished stages."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'm6_resume.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_claim_revisions=0,
        max_replans=0,
        max_concurrent_specialists=1,
        max_job_recovery_attempts=3,
        gemini_max_retries=0,
        global_24h_budget_tokens=150_000,
    )
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)
    store = SourceStore(settings)
    registry = create_default_registry(settings=settings, source_store=store)

    async with sf() as s:
        job, _ = await queue.enqueue_job(
            s, prompt="Compute metric A and metric B with crash recovery."
        )
        job_id = job.id

    counts = {
        "triage": 0,
        "plan": 0,
        "node_a": 0,
        "node_b": 0,
        "verify_calls": 0,
        "synth": 0,
    }
    crash_mode = {"trigger": "on_node_b"}

    async def _llm_resumable(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            counts["triage"] += 1
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Two branches.",
                        "suggested_roles": ["A", "B"],
                    }
                ),
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "_LeadPlanResponse":
            counts["plan"] += 1
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Run A then B sequentially under semaphore=1.",
                        "nodes": [
                            {
                                "node_id": "node_a",
                                "role_title": "Analyst A",
                                "objective": "Compute A = 10.",
                                "system_prompt": "Compute A.",
                                "allowed_tools": [],
                                "expected_claims": ["A = 10"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            },
                            {
                                "node_id": "node_b",
                                "role_title": "Analyst B",
                                "objective": "Compute B = 20.",
                                "system_prompt": "Compute B.",
                                "allowed_tools": [],
                                "expected_claims": ["B = 20"],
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
            if "node_id='node_a'" in req.prompt:
                counts["node_a"] += 1
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "action": "FINISH",
                            "summary": "Value A equals 10.",
                            "claims": [
                                {
                                    "claim_type": "COMPUTED",
                                    "claim_text": "Metric A equals 10.",
                                    "expression": "5 + 5",
                                }
                            ],
                            "evidence_gaps": [],
                        }
                    ),
                    prompt_tokens=10,
                    completion_tokens=15,
                    total_tokens=25,
                )
            counts["node_b"] += 1
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": "Value B equals 20.",
                        "claims": [
                            {
                                "claim_type": "COMPUTED",
                                "claim_text": "Metric B equals 20.",
                                "expression": "10 + 10",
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
            counts["verify_calls"] += 1
            return RawProviderReply(
                text=json.dumps({"verdict": "VERIFIED", "rationale": "Exact AST confirmation."}),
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
        counts["synth"] += 1
        return RawProviderReply(
            text=json.dumps(
                {
                    "executive_summary": (
                        "Resumed synthesis confirmed Metric A = 10 and Metric B = 20."
                    )
                }
            ),
            prompt_tokens=12,
            completion_tokens=18,
            total_tokens=30,
        )

    async def _crash_hook(_call_id: str, reply: RawProviderReply) -> None:
        if crash_mode["trigger"] == "on_node_b" and "Value B equals 20" in reply.text:
            raise _SimulatedCrash("Crash right after node_b external HTTP response!")
        if crash_mode["trigger"] == "on_second_verify" and counts["verify_calls"] == 2:
            raise _SimulatedCrash("Crash during VERIFYING claim 2!")

    provider_crash = GeminiProvider(
        settings,
        budget_service=budget,
        invoker=_llm_resumable,
        after_response_hook=_crash_hook,
    )
    pipeline_1 = ResearchPipeline(
        settings=settings,
        session_factory=sf,
        llm=provider_crash,
        registry=registry,
        source_store=store,
    )
    w1 = DurableWorker(
        worker_id="wrk_crash_1",
        session_factory=sf,
        settings=settings,
        handler=pipeline_1.as_worker_handler(),
        initial_status=JobStatus.PLANNING,
    )

    try:
        # Run 1: PLANNING succeeds + node_a succeeds -> crash during node_b!
        with pytest.raises(_SimulatedCrash):
            await w1.process_one_job()

        assert counts == {
            "triage": 1,
            "plan": 1,
            "node_a": 1,
            "node_b": 1,
            "verify_calls": 0,
            "synth": 0,
        }

        # Expire Worker 1 lease and recover orphan cleanly -> requeued with UNCERTAIN_OUTCOME.
        async with sf() as s:
            await s.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=60))
            )
            await s.commit()
        rec1 = await w1.recover_orphans()
        assert any(r["job_id"] == job_id and r["new_status"] == "QUEUED" for r in rec1)

        # Arm second crash on Claim 2 verification!
        crash_mode["trigger"] = "on_second_verify"
        pipeline_2 = ResearchPipeline(
            settings=settings,
            session_factory=sf,
            llm=provider_crash,
            registry=registry,
            source_store=store,
        )
        w2 = DurableWorker(
            worker_id="wrk_crash_2",
            session_factory=sf,
            settings=settings,
            handler=pipeline_2.as_worker_handler(),
            initial_status=JobStatus.PLANNING,
        )
        with pytest.raises(_SimulatedCrash):
            await w2.process_one_job()

        # Proof: PLANNING & node_a skipped; node_b completed; verify_calls hit 2.
        assert counts["triage"] == 1
        assert counts["plan"] == 1
        assert counts["node_a"] == 1
        assert counts["node_b"] == 2
        assert counts["verify_calls"] == 2

        # Expire Worker 2 lease, recover orphan again, and disable crashes for final completion.
        crash_mode["trigger"] = "none"
        async with sf() as s:
            await s.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=60))
            )
            await s.commit()
        rec2 = await w2.recover_orphans()
        assert any(r["job_id"] == job_id and r["new_status"] == "QUEUED" for r in rec2)

        provider_ok = GeminiProvider(settings, budget_service=budget, invoker=_llm_resumable)
        pipeline_3 = ResearchPipeline(
            settings=settings,
            session_factory=sf,
            llm=provider_ok,
            registry=registry,
            source_store=store,
        )
        w3 = DurableWorker(
            worker_id="wrk_ok_3",
            session_factory=sf,
            settings=settings,
            handler=pipeline_3.as_worker_handler(),
            initial_status=JobStatus.PLANNING,
        )
        assert await w3.process_one_job() == job_id

        # Proof: Claim 1 (already VERIFIED before crash 2) was skipped (+1 verify call only).
        assert counts["triage"] == 1
        assert counts["plan"] == 1
        assert counts["node_a"] == 1
        assert counts["node_b"] == 2
        assert counts["verify_calls"] == 3
        assert counts["synth"] == 1

        async with sf() as s:
            row = await s.get(Job, job_id)
            assert row is not None
            assert row.status == JobStatus.COMPLETED.value
            assert row.uncertain_tokens > 0
            assert row.uncertain_cost_usd > 0.0
            assert row.missing_gaps_json is not None
            assert any("billing-uncertain" in str(g) for g in row.missing_gaps_json)

            claims = (
                await s.execute(select(Claim).where(Claim.job_id == job_id))
            ).scalars().all()
            assert len(claims) == 2
            assert all(c.status == ClaimStatus.VERIFIED.value for c in claims)

            uncertain_rows = (
                await s.execute(
                    select(ProviderUsageLedger).where(
                        ProviderUsageLedger.job_id == job_id,
                        ProviderUsageLedger.outcome == CallOutcome.UNCERTAIN_OUTCOME.value,
                    )
                )
            ).scalars().all()
            assert len(uncertain_rows) == 2

            completed_nodes = (
                await s.execute(
                    select(TaskNode).where(
                        TaskNode.job_id == job_id,
                        TaskNode.status == TaskNodeStatus.COMPLETED.value,
                    )
                )
            ).scalars().all()
            assert len(completed_nodes) == 2
    finally:
        await engine.dispose()


async def test_live_gemini_end_to_end_pipeline_if_configured(tmp_path: Path) -> None:
    live_settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live_m6.db').as_posix()}",
        max_claim_revisions=1,
        max_replans=1,
    )
    if live_settings.gemini_api_key is None or not live_settings.gemini_api_key.get_secret_value():
        pytest.skip("AGENTFORGE_GEMINI_API_KEY not configured locally; live M6 test skipped.")

    engine = create_db_engine(live_settings.database_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(live_settings)
    store = SourceStore(live_settings)
    registry = create_default_registry(settings=live_settings, source_store=store)
    provider = GeminiProvider(live_settings)
    pipeline = ResearchPipeline(
        settings=live_settings,
        session_factory=sf,
        llm=provider,
        registry=registry,
        source_store=store,
    )
    worker = DurableWorker(
        worker_id="wrk_live_m6",
        session_factory=sf,
        settings=live_settings,
        handler=pipeline.as_worker_handler(),
        initial_status=JobStatus.PLANNING,
    )

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(
                s, prompt="What is 15% of 200? Reply concisely with the numeric answer."
            )
            jid = job.id

        assert await worker.process_one_job() == jid
        async with sf() as s:
            row = await s.get(Job, jid)
            assert row is not None
            assert row.status in (JobStatus.COMPLETED.value, JobStatus.PARTIAL.value)
            assert row.final_answer is not None and len(row.final_answer.strip()) > 0
            assert "30" in row.final_answer
            events = (
                await s.execute(select(JobEvent).where(JobEvent.job_id == jid))
            ).scalars().all()
            etypes = {e.event_type for e in events}
            assert "PIPELINE_PLAN_CHECKPOINT" in etypes
            assert "PIPELINE_SYNTHESIS_CHECKPOINT" in etypes
    finally:
        await engine.dispose()
