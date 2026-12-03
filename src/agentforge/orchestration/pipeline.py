"""End-to-end durable ResearchPipeline wiring M2-M5 into resumable M6 stages."""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import Settings
from agentforge.jobs.queue import JobQueueService
from agentforge.jobs.worker import JobHandler, LeaseLostError, WorkerExecutionResult
from agentforge.llm.base import LLMProvider
from agentforge.orchestration.checkpoints import (
    load_checkpoint_state,
    save_plan_checkpoint,
    save_synthesis_checkpoint,
    save_verification_checkpoint,
)
from agentforge.orchestration.dag import DAGExecutionResult, TaskDAGOrchestrator
from agentforge.orchestration.lead import LeadPlanner
from agentforge.orchestration.schemas import TaskDAGPlan
from agentforge.orchestration.synthesizer import ReportSynthesizer
from agentforge.retrieval.store import SourceStore
from agentforge.storage.enums import JobStatus
from agentforge.storage.models import Job
from agentforge.tools.registry import CapabilityRegistry
from agentforge.verification.engine import VerificationEngine


class ResearchPipeline:
    """Executes PLANNING -> EXECUTING -> VERIFYING -> SYNTHESIZING with crash checkpoints."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        llm: LLMProvider,
        registry: CapabilityRegistry,
        source_store: SourceStore | None = None,
        lead_planner: LeadPlanner | None = None,
        dag_orchestrator: TaskDAGOrchestrator | None = None,
        verification_engine: VerificationEngine | None = None,
        synthesizer: ReportSynthesizer | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._llm = llm
        self._registry = registry
        self._source_store = source_store or SourceStore(settings)
        self._queue = JobQueueService(settings)
        self._lead = lead_planner or LeadPlanner(settings=settings, llm=llm, registry=registry)
        self._dag = dag_orchestrator or TaskDAGOrchestrator(
            settings=settings,
            session_factory=session_factory,
            llm=llm,
            registry=registry,
            lead_planner=self._lead,
        )
        self._verifier = verification_engine or VerificationEngine(
            settings=settings,
            session_factory=session_factory,
            llm=llm,
            source_store=self._source_store,
        )
        self._synthesizer = synthesizer or ReportSynthesizer(
            settings=settings,
            session_factory=session_factory,
            llm=llm,
            source_store=self._source_store,
        )
        self._cancel_event = cancel_event

    async def _advance_stage(
        self,
        *,
        job_id: str,
        worker_id: str | None,
        status: JobStatus,
    ) -> None:
        if worker_id is None:
            return
        async with self._session_factory() as stage_sess:
            ok = await self._queue.update_job_stage(
                stage_sess,
                job_id=job_id,
                worker_id=worker_id,
                status=status,
            )
            if not ok:
                raise LeaseLostError(
                    f"Worker '{worker_id}' lost ownership of job '{job_id}' before {status.value}."
                )

    async def run_job(self, _session: AsyncSession, job: Job) -> WorkerExecutionResult:
        """Run or resume a claimed job cleanly across all 4 durable orchestration stages."""
        job_id = job.id
        worker_id = job.worker_id

        checkpoint = await load_checkpoint_state(self._session_factory, job_id=job_id)
        if checkpoint.synthesis_result is not None:
            cached = checkpoint.synthesis_result
            return WorkerExecutionResult(
                status=JobStatus(cached.status),
                final_answer=cached.rendered_answer,
                missing_gaps=list(cached.missing_gaps),
            )

        # Stage 1: PLANNING (skipped seamlessly if PIPELINE_PLAN_CHECKPOINT already exists).
        await self._advance_stage(job_id=job_id, worker_id=worker_id, status=JobStatus.PLANNING)
        if checkpoint.plan is not None:
            plan = checkpoint.plan
        else:
            async with self._session_factory() as plan_sess:
                plan = await self._lead.create_plan(
                    plan_sess,
                    job_id=job_id,
                    prompt=job.prompt,
                )
            await save_plan_checkpoint(
                self._session_factory,
                job_id=job_id,
                plan=plan,
                settings=self._settings,
            )

        # Stage 2: EXECUTING (reuses completed TaskNode outputs and updates plan on replans).
        await self._advance_stage(job_id=job_id, worker_id=worker_id, status=JobStatus.EXECUTING)

        async def _persist_replanned(updated_plan: TaskDAGPlan) -> None:
            await save_plan_checkpoint(
                self._session_factory,
                job_id=job_id,
                plan=updated_plan,
                settings=self._settings,
                event_message="Updated TaskDAGPlan checkpoint after replanning",
            )

        pre_completed_keys = set(checkpoint.completed_outputs.keys())
        dag_result: DAGExecutionResult = await self._dag.execute_plan(
            job_id=job_id,
            prompt=job.prompt,
            plan=plan,
            cancel_event=self._cancel_event,
            pre_completed_outputs=checkpoint.completed_outputs,
            existing_node_ids=checkpoint.existing_logical_node_ids,
            on_plan_updated=_persist_replanned,
        )
        if dag_result.status == "FAILED" and not dag_result.completed_outputs:
            raise RuntimeError(
                f"All specialist execution branches failed: {dag_result.failed_nodes}"
            )

        executed_new_nodes = set(dag_result.completed_outputs.keys()) != pre_completed_keys

        # Stage 3: VERIFYING (skips finalized claims; uses cached report if nothing new ran).
        await self._advance_stage(job_id=job_id, worker_id=worker_id, status=JobStatus.VERIFYING)
        if checkpoint.verification_report is not None and not executed_new_nodes:
            verification_report = checkpoint.verification_report
        else:
            verification_report = await self._verifier.verify_specialist_outputs(
                job_id=job_id,
                specialist_outputs=list(dag_result.completed_outputs.values()),
            )
            await save_verification_checkpoint(
                self._session_factory,
                job_id=job_id,
                report=verification_report,
                settings=self._settings,
            )

        # Stage 4: SYNTHESIZING (strictly cites VERIFIED claims & honest PARTIAL gaps).
        await self._advance_stage(job_id=job_id, worker_id=worker_id, status=JobStatus.SYNTHESIZING)
        synthesis_result = await self._synthesizer.synthesize(
            job_id=job_id,
            prompt=job.prompt,
            dag_result=dag_result,
            verification_report=verification_report,
            uncertain_provider_calls=checkpoint.uncertain_provider_calls,
        )
        await save_synthesis_checkpoint(
            self._session_factory,
            job_id=job_id,
            result=synthesis_result,
            settings=self._settings,
        )

        return WorkerExecutionResult(
            status=JobStatus(synthesis_result.status),
            final_answer=synthesis_result.rendered_answer,
            missing_gaps=list(synthesis_result.missing_gaps),
        )

    def as_worker_handler(self) -> JobHandler:
        """Return JobHandler callback suitable for DurableWorker(handler=...)."""
        return self.run_job
