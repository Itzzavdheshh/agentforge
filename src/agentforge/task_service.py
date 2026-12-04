"""Shared sanitized application service powering both MCP tools and the web dashboard."""

from __future__ import annotations

import re
from collections.abc import Callable
from importlib import metadata
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import APP_NAME, APP_VERSION, MILESTONE_ID, Settings, redact_secrets
from agentforge.jobs.budget import BudgetReservationService, EmergencyStopError
from agentforge.jobs.queue import JobQueueService, QueueFullError
from agentforge.mcp_schemas import (
    CompareRunsResponse,
    RunMetricsSummary,
    RunTaskReceipt,
    TaskResultContract,
    TaskStatusResponse,
)
from agentforge.orchestration.checkpoints import (
    EvidenceSourceRef,
    JobSynthesisResult,
    VerifiedFindingItem,
    sanitize_json_payload,
)
from agentforge.retrieval.store import SourceStore
from agentforge.security.operator import is_emergency_stop_active
from agentforge.storage.enums import (
    ACTIVE_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    CallOutcome,
    ClaimStatus,
    JobStatus,
    TaskNodeStatus,
)
from agentforge.storage.models import (
    AgentMessage,
    Claim,
    ClaimRevision,
    Job,
    JobEvent,
    ProviderUsageLedger,
    TaskNode,
)

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
VALID_MODES = frozenset({"multi_agent", "single_agent"})


class TaskValidationError(ValueError):
    """Raised when public task arguments fail validation or policy caps."""


class TaskNotFoundError(ValueError):
    """Raised with an opaque message when a job_id is malformed or absent."""


def validate_job_id(job_id: str) -> str:
    """Validate CSPRNG job_id format strictly before querying storage."""
    cleaned = job_id.strip()
    if not JOB_ID_RE.fullmatch(cleaned):
        raise TaskNotFoundError("Task not found for the supplied job_id.")
    return cleaned


def _elapsed_seconds(job: Job) -> float | None:
    if job.started_at is None or job.completed_at is None:
        return None
    return round(max(0.0, (job.completed_at - job.started_at).total_seconds()), 3)


def compute_run_summary(
    *,
    job: Job,
    synthesis: JobSynthesisResult | None,
    claims: list[Claim],
    sources_count: int,
) -> RunMetricsSummary:
    """Build normalized per-run metrics summary for compare_runs and task cards."""
    if synthesis is not None:
        verified_count = len(synthesis.verified_findings)
        unverified_count = len(synthesis.unverified_claims)
        removed_count = synthesis.removed_claims_count
        ev_count = len(synthesis.evidence_sources)
        is_partial = synthesis.is_partial
    else:
        verified_count = sum(1 for c in claims if c.status == ClaimStatus.VERIFIED.value)
        unverified_count = sum(1 for c in claims if c.status == ClaimStatus.UNVERIFIED.value)
        removed_count = sum(1 for c in claims if c.status == ClaimStatus.REMOVED.value)
        ev_count = sources_count
        is_partial = job.status == JobStatus.PARTIAL.value

    return RunMetricsSummary(
        job_id=job.id,
        status=job.status,
        mode=job.mode,
        is_partial=is_partial,
        verified_findings_count=verified_count,
        unverified_claims_count=unverified_count,
        removed_claims_count=removed_count,
        evidence_sources_count=ev_count,
        total_tokens=job.actual_tokens + job.reserved_tokens + job.uncertain_tokens,
        total_cost_usd=round(
            job.actual_cost_usd + job.reserved_cost_usd + job.uncertain_cost_usd, 6
        ),
        uncertain_tokens=job.uncertain_tokens,
        elapsed_seconds=_elapsed_seconds(job),
    )


class TaskApplicationService:
    """Shared sanitized task submission, inspection, comparison, and overview logic."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        on_job_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._sf = session_factory
        self._settings = settings
        self._queue = JobQueueService(settings)
        self._source_store = SourceStore(settings)
        self._budget = BudgetReservationService(settings)
        self._on_job_enqueued = on_job_enqueued

    def ping_payload(self) -> dict[str, str]:
        """Return safe readiness ping metadata."""
        return {
            "status": "ok",
            "service": "agentforge",
            "version": APP_VERSION,
            "milestone": MILESTONE_ID,
        }

    def server_info_payload(self) -> dict[str, Any]:
        """Return safe non-secret server capabilities metadata."""
        return {
            "service": "agentforge",
            "version": APP_VERSION,
            "milestone": MILESTONE_ID,
            "mcp_sdk_version": metadata.version("mcp"),
            "transport": "streamable-http",
            "endpoint": "/mcp",
            "auth_required": False,
            "capabilities": [
                "readiness",
                "multi_agent_orchestration",
                "single_agent_baseline",
                "evidence_verification",
                "run_comparison",
            ],
        }

    async def submit_job(
        self,
        *,
        prompt: str,
        mode: str = "multi_agent",
        idempotency_key: str | None = None,
        budget_tokens: int | None = None,
        budget_usd: float | None = None,
    ) -> dict[str, Any]:
        """Validate, enqueue, and acknowledge a multi-agent or baseline job cleanly."""
        cleaned_prompt = prompt.strip()
        if len(cleaned_prompt) < 3 or len(cleaned_prompt) > 8000:
            raise TaskValidationError("Prompt must be between 3 and 8000 characters.")
        cleaned_mode = mode.strip()
        if cleaned_mode not in VALID_MODES:
            raise TaskValidationError("Invalid mode: expected 'multi_agent' or 'single_agent'.")

        max_job_tokens = min(
            self._settings.default_job_budget_tokens,
            self._settings.global_24h_budget_tokens,
        )
        max_job_usd = min(
            self._settings.default_job_budget_usd,
            self._settings.global_24h_budget_usd,
        )
        if budget_tokens is not None and (budget_tokens < 100 or budget_tokens > max_job_tokens):
            raise TaskValidationError(
                f"budget_tokens must be between 100 and {max_job_tokens}."
            )
        if budget_usd is not None and (budget_usd <= 0.0 or budget_usd > max_job_usd):
            raise TaskValidationError(f"budget_usd must be > 0 and <= {max_job_usd}.")

        secrets_list = self._settings.active_secrets()
        try:
            async with self._sf() as session:
                job, created = await self._queue.enqueue_job(
                    session,
                    prompt=cleaned_prompt,
                    mode=cleaned_mode,
                    idempotency_key=idempotency_key.strip() if idempotency_key else None,
                    budget_tokens=budget_tokens,
                    budget_usd=budget_usd,
                )
        except (EmergencyStopError, QueueFullError) as exc:
            raise TaskValidationError(redact_secrets(str(exc), secrets_list)) from None

        if self._on_job_enqueued is not None:
            self._on_job_enqueued()

        return RunTaskReceipt(
            job_id=job.id,
            status=job.status,
            mode=job.mode,
            deduplicated=not created,
            created_at=job.created_at.isoformat(),
        ).model_dump(mode="json")

    async def get_task_status(self, job_id: str) -> dict[str, Any]:
        """Return sanitized execution status, node counts, and claim counts for `job_id`."""
        jid = validate_job_id(job_id)
        async with self._sf() as session:
            job = await session.get(Job, jid)
            if job is None:
                raise TaskNotFoundError("Task not found for the supplied job_id.")

            nodes = (
                await session.execute(select(TaskNode).where(TaskNode.job_id == jid))
            ).scalars().all()
            claims = (
                await session.execute(select(Claim).where(Claim.job_id == jid))
            ).scalars().all()
            ledger = (
                await session.execute(
                    select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == jid)
                )
            ).scalars().all()

            node_counts = {
                st.value.lower(): sum(1 for n in nodes if n.status == st.value)
                for st in TaskNodeStatus
            }
            claim_counts = {
                st.value.lower(): sum(1 for c in claims if c.status == st.value)
                for st in ClaimStatus
            }
            uncertain_calls = sum(
                1
                for row in ledger
                if row.outcome
                in (CallOutcome.UNCERTAIN_OUTCOME.value, CallOutcome.TIMEOUT_UNCERTAIN.value)
            )
            resp = TaskStatusResponse(
                job_id=job.id,
                status=job.status,
                mode=job.mode,
                attempt_count=job.attempt_count,
                is_terminal=job.status in TERMINAL_JOB_STATUSES,
                node_counts=node_counts,
                claim_counts=claim_counts,
                uncertain_calls=uncertain_calls,
                created_at=job.created_at.isoformat(),
                started_at=job.started_at.isoformat() if job.started_at else None,
                completed_at=job.completed_at.isoformat() if job.completed_at else None,
            )
            if session.in_transaction():
                await session.rollback()
            return resp.model_dump(mode="json")

