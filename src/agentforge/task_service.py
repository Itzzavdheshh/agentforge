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
    FailureCategory,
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


class TaskRetryConflictError(ValueError):
    """Raised when a retry request conflicts with current task, cooldown, or policy state."""


_EVIDENCE_CLASSIFICATION_BY_TYPE: dict[str, str] = {
    "SOURCED": "EXTERNAL_SOURCE",
    "COMPUTED": "DETERMINISTIC_MATH",
    "REASONED": "LOGICAL_REASONING",
}

_PROVIDER_UNAVAILABLE_CATS = frozenset(
    {
        FailureCategory.PROVIDER_UNAVAILABLE.value,
        FailureCategory.PRE_DISPATCH_CONNECT.value,
        FailureCategory.TIMEOUT_UNCERTAIN.value,
        FailureCategory.AMBIGUOUS_PROVIDER_ERROR.value,
        FailureCategory.CIRCUIT_OPEN.value,
    }
)
_RATE_LIMIT_CATS = frozenset({FailureCategory.RATE_LIMIT.value})
_PERMANENT_CONFIG_CATS = frozenset(
    {
        FailureCategory.AUTH_OR_PERMISSION.value,
        FailureCategory.CLIENT_INVALID.value,
        FailureCategory.PRE_DISPATCH_VALIDATION.value,
        FailureCategory.BUDGET_EXCEEDED.value,
        FailureCategory.EMERGENCY_STOP.value,
    }
)


def _classify_evidence_type(claim_type: str) -> str:
    return _EVIDENCE_CLASSIFICATION_BY_TYPE.get(claim_type.upper(), "LOGICAL_REASONING")


def _build_failure_and_retry_summary(
    *,
    job: Job,
    nodes: list[TaskNode],
    events: list[JobEvent],
    ledger: list[ProviderUsageLedger],
    circuit_status: dict[str, Any],
    emergency_stop: bool,
    settings: Settings,
    secrets_list: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Derive sanitized failure classification and safe partial-retry availability."""
    max_attempts = max(1, settings.max_job_recovery_attempts + 1)
    preserved_completed = sum(1 for n in nodes if n.status == TaskNodeStatus.COMPLETED.value)
    failed_nodes = [n for n in nodes if n.status == TaskNodeStatus.FAILED.value]
    cancelled_nodes = [n for n in nodes if n.status == TaskNodeStatus.CANCELLED.value]
    recoverable_node_ids = [
        str((n.spec_json or {}).get("logical_node_id") or n.id)
        for n in nodes
        if n.status != TaskNodeStatus.COMPLETED.value
    ]

    unresolved_failed_ledger = [
        row
        for idx, row in enumerate(ledger)
        if row.outcome != CallOutcome.SUCCEEDED.value
        and (row.error_category is not None or row.error_message is not None)
        and not any(
            later.outcome == CallOutcome.SUCCEEDED.value
            and later.task_id == row.task_id
            and later.request_hash == row.request_hash
            for later in ledger[idx + 1 :]
        )
    ]
    latest_err_row = unresolved_failed_ledger[-1] if unresolved_failed_ledger else None
    has_plan_checkpoint = any(e.event_type == "PIPELINE_PLAN_CHECKPOINT" for e in events)
    has_verif_checkpoint = any(e.event_type == "PIPELINE_VERIFICATION_CHECKPOINT" for e in events)

    is_open = bool(circuit_status.get("is_open", False))
    cooldown_sec = float(circuit_status.get("cooldown_remaining_seconds", 0.0) or 0.0)
    used_tokens = job.actual_tokens + job.reserved_tokens + job.uncertain_tokens
    used_cost = job.actual_cost_usd + job.reserved_cost_usd + job.uncertain_cost_usd
    budget_exhausted = used_tokens >= job.budget_tokens or used_cost >= job.budget_usd

    partial_from_evidence_gaps_only = (
        job.status == JobStatus.PARTIAL.value
        and job.mode == "multi_agent"
        and bool(nodes)
        and not recoverable_node_ids
        and not failed_nodes
        and not cancelled_nodes
        and not unresolved_failed_ledger
    )

    has_failure = not partial_from_evidence_gaps_only and (
        job.status in (JobStatus.PARTIAL.value, JobStatus.FAILED.value, JobStatus.INTERRUPTED.value)
        or bool(failed_nodes)
        or bool(cancelled_nodes)
    )

    failure_summary: dict[str, Any] | None = None
    failure_kind: str | None = None
    if has_failure:
        err_cat = latest_err_row.error_category if latest_err_row else None
        raw_err = (
            (latest_err_row.error_message if latest_err_row else None)
            or (failed_nodes[0].output_summary if failed_nodes else None)
            or job.error_message
            or ""
        )
        safe_err = redact_secrets(raw_err, secrets_list).strip()
        lower_err = safe_err.lower()

        if err_cat in _RATE_LIMIT_CATS or "429" in lower_err or "rate limit" in lower_err:
            failure_kind = "rate_limited"
            failure_label = "Rate Limiting"
        elif (
            err_cat in _PERMANENT_CONFIG_CATS
            or "unauthorizedtoolerror" in lower_err
            or "api key" in lower_err
            or "budget" in lower_err
            or "emergency_stop" in lower_err
        ):
            failure_kind = "permanent_config"
            failure_label = "Permanent Provider / Configuration Error"
        elif (
            err_cat in _PROVIDER_UNAVAILABLE_CATS
            or "503" in lower_err
            or "500" in lower_err
            or "unavailable" in lower_err
            or "circuit breaker" in lower_err
            or "timed out" in lower_err
            or "timeout" in lower_err
        ):
            failure_kind = "provider_unavailable"
            failure_label = "Temporary Provider Unavailability"
        else:
            failure_kind = "internal_execution"
            failure_label = "Internal Execution / Worker Interruption"

        if failed_nodes:
            fn_ids = [
                f"{(n.spec_json or {}).get('logical_node_id') or n.id} ({n.role_title})"
                for n in failed_nodes
            ]
            failed_stage = f"EXECUTING · {', '.join(fn_ids[:3])}"
        elif has_verif_checkpoint and job.status == JobStatus.FAILED.value:
            failed_stage = "SYNTHESIZING"
        elif has_plan_checkpoint and not nodes and job.status == JobStatus.FAILED.value:
            failed_stage = "EXECUTING"
        elif job.status == JobStatus.PARTIAL.value and cancelled_nodes:
            failed_stage = "EXECUTING · Cancelled dependent branch(es)"
        else:
            failed_stage = "PLANNING" if not has_plan_checkpoint else job.status

        if not safe_err:
            if cancelled_nodes and not failed_nodes:
                safe_err = "One or more downstream branches were cancelled or incomplete."
            elif job.status == JobStatus.INTERRUPTED.value:
                safe_err = "Worker lease expired before completion; checkpoints preserved."
            else:
                safe_err = f"Execution ended with status {job.status}."

        failure_summary = {
            "category": failure_kind,
            "category_label": failure_label,
            "failed_stage": failed_stage,
            "explanation": safe_err[:360],
            "provider_error_category": err_cat,
            "failed_node_ids": [
                str((n.spec_json or {}).get("logical_node_id") or n.id) for n in failed_nodes
            ],
            "cancelled_node_ids": [
                str((n.spec_json or {}).get("logical_node_id") or n.id) for n in cancelled_nodes
            ],
            "preserved_completed_nodes": preserved_completed,
        }

    # Determine retry availability honestly against guardrails & caps.
    if job.status in ACTIVE_JOB_STATUSES or job.status == JobStatus.QUEUED.value:
        retry_status = "in_progress"
        can_retry = False
        retry_reason = f"Task is currently {job.status}; wait for execution to finish."
    elif job.status == JobStatus.COMPLETED.value and not failed_nodes and not cancelled_nodes:
        retry_status = "not_needed"
        can_retry = False
        retry_reason = "Task completed with no failed or cancelled branches."
    elif partial_from_evidence_gaps_only:
        retry_status = "not_needed"
        can_retry = False
        retry_reason = (
            "All specialist branches completed; remaining evidence gaps require additional "
            "input or sources, not another retry."
        )
    elif emergency_stop:
        retry_status = "unavailable"
        can_retry = False
        retry_reason = "Operator EMERGENCY_STOP is active; retries are disabled."
    elif failure_kind == "permanent_config":
        retry_status = "unavailable"
        can_retry = False
        retry_reason = (
            "Permanent configuration, authorization, or budget policy error cannot be "
            "resolved by retrying without updating configuration."
        )
    elif budget_exhausted:
        retry_status = "exhausted"
        can_retry = False
        retry_reason = (
            f"Per-job budget limit exhausted ({used_tokens}/{job.budget_tokens} tokens, "
            f"${used_cost:.4f}/${job.budget_usd:.2f})."
        )
    elif job.attempt_count >= max_attempts:
        retry_status = "exhausted"
        can_retry = False
        retry_reason = (
            f"Recovery attempt limit reached ({job.attempt_count}/{max_attempts} attempts used)."
        )
    elif is_open and cooldown_sec > 0.0:
        retry_status = "cooldown"
        can_retry = False
        retry_reason = (
            f"Provider circuit breaker is OPEN; wait {cooldown_sec}s before retrying."
        )
    else:
        retry_status = "available"
        can_retry = True
        if job.mode == "multi_agent" and preserved_completed > 0:
            retry_reason = (
                f"Safe partial retry available: preserves {preserved_completed} completed "
                f"branch(es) & verified checkpoints and retries {len(recoverable_node_ids)} "
                f"incomplete branch(es)."
            )
        elif has_plan_checkpoint and job.mode == "multi_agent":
            retry_reason = (
                "Safe checkpoint resume available: reuses saved DAG plan and retries failed stage."
            )
        else:
            retry_reason = (
                "Retry available within remaining attempt and budget limits "
                f"({job.attempt_count}/{max_attempts} attempts used)."
            )

    retry_info: dict[str, Any] = {
        "retry_status": retry_status,
        "can_retry": can_retry,
        "reason": retry_reason,
        "attempts_used": job.attempt_count,
        "max_attempts": max_attempts,
        "preserved_completed_nodes": preserved_completed,
        "recoverable_nodes": recoverable_node_ids,
        "circuit_open": is_open,
        "cooldown_remaining_seconds": cooldown_sec,
    }
    return failure_summary, retry_info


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
        circuit_status_fn: Callable[[], dict[str, Any]] | None = None,
        worker_running_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._sf = session_factory
        self._settings = settings
        self._queue = JobQueueService(settings)
        self._source_store = SourceStore(settings)
        self._budget = BudgetReservationService(settings)
        self._on_job_enqueued = on_job_enqueued
        self._circuit_status_fn = circuit_status_fn
        self._worker_running_fn = worker_running_fn

    def _get_circuit_status(self) -> dict[str, Any]:
        if self._circuit_status_fn is not None:
            return dict(self._circuit_status_fn())
        return {
            "is_open": False,
            "cooldown_remaining_seconds": 0.0,
            "consecutive_failures": 0,
            "failure_threshold": 0,
        }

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
        """Return sanitized execution status, node counts, claim counts, and retry info."""
        jid = validate_job_id(job_id)
        secrets_list = self._settings.active_secrets()
        async with self._sf() as session:
            job = await session.get(Job, jid)
            if job is None:
                raise TaskNotFoundError("Task not found for the supplied job_id.")

            nodes = list(
                (await session.execute(select(TaskNode).where(TaskNode.job_id == jid)))
                .scalars()
                .all()
            )
            claims = list(
                (await session.execute(select(Claim).where(Claim.job_id == jid))).scalars().all()
            )
            events = list(
                (
                    await session.execute(
                        select(JobEvent).where(JobEvent.job_id == jid).order_by(JobEvent.id)
                    )
                )
                .scalars()
                .all()
            )
            ledger = list(
                (
                    await session.execute(
                        select(ProviderUsageLedger)
                        .where(ProviderUsageLedger.job_id == jid)
                        .order_by(ProviderUsageLedger.created_at)
                    )
                )
                .scalars()
                .all()
            )
            stop_active = await is_emergency_stop_active(session, self._settings)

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
            failure_summary, retry_info = _build_failure_and_retry_summary(
                job=job,
                nodes=nodes,
                events=events,
                ledger=ledger,
                circuit_status=self._get_circuit_status(),
                emergency_stop=stop_active,
                settings=self._settings,
                secrets_list=secrets_list,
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
                failure_summary=failure_summary,
                retry_info=retry_info,
            )
            if session.in_transaction():
                await session.rollback()
            return resp.model_dump(mode="json")

    async def retry_failed_work(
        self, job_id: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        """Safely resume failed/partial/interrupted work without resetting completed branches."""
        jid = validate_job_id(job_id)
        secrets_list = self._settings.active_secrets()
        circuit_status = self._get_circuit_status()

        async with self._sf() as session:
            job = await session.get(Job, jid)
            if job is None:
                raise TaskNotFoundError("Task not found for the supplied job_id.")
            nodes = list(
                (await session.execute(select(TaskNode).where(TaskNode.job_id == jid)))
                .scalars()
                .all()
            )
            events = list(
                (
                    await session.execute(
                        select(JobEvent).where(JobEvent.job_id == jid).order_by(JobEvent.id)
                    )
                )
                .scalars()
                .all()
            )
            ledger = list(
                (
                    await session.execute(
                        select(ProviderUsageLedger)
                        .where(ProviderUsageLedger.job_id == jid)
                        .order_by(ProviderUsageLedger.created_at)
                    )
                )
                .scalars()
                .all()
            )
            stop_active = await is_emergency_stop_active(session, self._settings)
            _, retry_info = _build_failure_and_retry_summary(
                job=job,
                nodes=nodes,
                events=events,
                ledger=ledger,
                circuit_status=circuit_status,
                emergency_stop=stop_active,
                settings=self._settings,
                secrets_list=secrets_list,
            )
            if session.in_transaction():
                await session.rollback()

            if not retry_info["can_retry"]:
                raise TaskRetryConflictError(str(retry_info["reason"]))

            try:
                requeue_res = await self._queue.requeue_resumable_job(
                    session,
                    job_id=jid,
                    max_attempts=int(retry_info["max_attempts"]),
                    reason=(
                        reason.strip()
                        if reason and reason.strip()
                        else "Checkpoint-preserving partial/failed retry requested via dashboard."
                    ),
                )
            except (EmergencyStopError, QueueFullError) as exc:
                raise TaskRetryConflictError(redact_secrets(str(exc), secrets_list)) from None

        if requeue_res is None:
            raise TaskNotFoundError("Task not found for the supplied job_id.")
        if not requeue_res.get("requeued"):
            raise TaskRetryConflictError(
                f"Task is no longer eligible for retry ({requeue_res.get('reason')})."
            )

        if self._on_job_enqueued is not None:
            self._on_job_enqueued()

        return {
            "job_id": jid,
            "status": str(requeue_res["status"]),
            "previous_status": str(requeue_res["previous_status"]),
            "attempt_count": int(requeue_res["attempt_count"]),
            "preserved_completed_nodes": int(requeue_res["preserved_completed_nodes"]),
            "recoverable_nodes": list(requeue_res["recoverable_nodes"]),
        }

    async def get_task_result(self, job_id: str) -> dict[str, Any]:
        """Return the strict 12-field verified research & baseline output contract."""
        jid = validate_job_id(job_id)
        secrets_list = self._settings.active_secrets()

        async with self._sf() as session:
            job = await session.get(Job, jid)
            if job is None:
                raise TaskNotFoundError("Task not found for the supplied job_id.")

            latest_resume_id = int(
                (
                    await session.execute(
                        select(func.coalesce(func.max(JobEvent.id), 0)).where(
                            JobEvent.job_id == jid,
                            JobEvent.event_type == "JOB_RESUMED_REQUEUED",
                        )
                    )
                ).scalar_one()
            )
            synth_event = (
                await session.execute(
                    select(JobEvent)
                    .where(
                        JobEvent.job_id == jid,
                        JobEvent.event_type == "PIPELINE_SYNTHESIS_CHECKPOINT",
                        JobEvent.id > latest_resume_id,
                    )
                    .order_by(JobEvent.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

            synthesis: JobSynthesisResult | None = None
            if synth_event is not None and isinstance(synth_event.metadata_json, dict):
                rep_data = synth_event.metadata_json.get("report")
                if isinstance(rep_data, dict):
                    synthesis = JobSynthesisResult.model_validate(rep_data)

            claims = (
                await session.execute(
                    select(Claim).where(Claim.job_id == jid).order_by(Claim.created_at.asc())
                )
            ).scalars().all()
            revisions = (
                await session.execute(
                    select(ClaimRevision)
                    .where(ClaimRevision.job_id == jid)
                    .order_by(ClaimRevision.attempt_no.asc(), ClaimRevision.id.asc())
                )
            ).scalars().all()
            nodes = (
                await session.execute(select(TaskNode).where(TaskNode.job_id == jid))
            ).scalars().all()
            sources = await self._source_store.list_sources_for_job(session, job_id=jid, limit=200)
            sources_by_id = {s.id: s for s in sources}
            latest_rev_by_claim: dict[str, ClaimRevision] = {}
            for rev in revisions:
                latest_rev_by_claim[rev.claim_id] = rev

            def _enrich_finding(raw_finding: dict[str, Any]) -> dict[str, Any]:
                cid = str(raw_finding.get("claim_id") or "")
                ctype = str(raw_finding.get("claim_type") or "REASONED").upper()
                rev = latest_rev_by_claim.get(cid)
                sids = list(raw_finding.get("source_ids") or [])
                attributions = [
                    {
                        "source_id": sources_by_id[sid].id,
                        "url": sources_by_id[sid].url,
                        "title": sources_by_id[sid].title,
                        "content_hash": sources_by_id[sid].content_hash,
                    }
                    for sid in sids
                    if sid in sources_by_id
                ]
                checker_notes = str(raw_finding.get("checker_notes") or "")
                if not checker_notes and rev is not None and rev.reviewer_notes:
                    checker_notes = redact_secrets(rev.reviewer_notes, secrets_list)
                det_passed = raw_finding.get("deterministic_check_passed")
                if det_passed is None and rev is not None:
                    det_passed = rev.deterministic_check_passed
                enriched = dict(raw_finding)
                enriched["verification_status"] = str(
                    raw_finding.get("verification_status") or ClaimStatus.VERIFIED.value
                )
                enriched["evidence_classification"] = (
                    str(raw_finding.get("evidence_classification") or "")
                    or _classify_evidence_type(ctype)
                )
                enriched["checker_notes"] = checker_notes
                enriched["deterministic_check_passed"] = det_passed
                enriched["source_attributions"] = attributions
                return enriched

            if synthesis is not None:
                verified_findings = [
                    _enrich_finding(f.model_dump(mode="json")) for f in synthesis.verified_findings
                ]
                evidence_sources = [s.model_dump(mode="json") for s in synthesis.evidence_sources]
                unverified_claims = list(synthesis.unverified_claims)
                removed_count = synthesis.removed_claims_count
                failed_branches = dict(synthesis.failed_branches)
                missing_gaps = list(synthesis.missing_gaps)
                metrics_dict = synthesis.verification_metrics.model_dump(mode="json")
                is_partial = synthesis.is_partial or job.status == JobStatus.PARTIAL.value
            else:
                verified_findings = [
                    _enrich_finding(
                        VerifiedFindingItem(
                            claim_id=c.id,
                            author_agent=c.author_agent,
                            claim_type=c.claim_type,
                            statement=redact_secrets(c.claim_text, secrets_list),
                            source_ids=list((c.support_payload_json or {}).get("source_ids") or []),
                            expression=(c.support_payload_json or {}).get("expression"),
                        ).model_dump(mode="json")
                    )
                    for c in claims
                    if c.status == ClaimStatus.VERIFIED.value
                ]
                evidence_sources = [
                    EvidenceSourceRef(
                        source_id=s.id,
                        url=s.url,
                        title=s.title,
                        content_hash=s.content_hash,
                    ).model_dump(mode="json")
                    for s in sources
                ]
                unverified_claims = [
                    redact_secrets(f"{c.author_agent}: {c.claim_text}", secrets_list)
                    for c in claims
                    if c.status == ClaimStatus.UNVERIFIED.value
                ]
                removed_count = sum(1 for c in claims if c.status == ClaimStatus.REMOVED.value)
                failed_branches = {
                    str((n.spec_json or {}).get("logical_node_id") or n.id): redact_secrets(
                        n.output_summary or "Failed", secrets_list
                    )
                    for n in nodes
                    if n.status == TaskNodeStatus.FAILED.value
                }
                missing_gaps = [str(g) for g in (job.missing_gaps_json or [])]
                if job.error_message:
                    missing_gaps.append(redact_secrets(job.error_message, secrets_list))
                metrics_dict = {
                    "total_claims": len(claims),
                    "verified_count": len(verified_findings),
                    "unverified_count": len(unverified_claims),
                    "removed_count": removed_count,
                }
                is_partial = job.status == JobStatus.PARTIAL.value

            if job.missing_gaps_json and not missing_gaps:
                missing_gaps = [str(g) for g in job.missing_gaps_json]

            safe_answer = (
                redact_secrets(job.final_answer, secrets_list)
                if job.final_answer is not None
                else None
            )
            budget_and_timings: dict[str, Any] = {
                "budget_tokens_limit": job.budget_tokens,
                "budget_usd_limit": job.budget_usd,
                "actual_tokens": job.actual_tokens,
                "reserved_tokens": job.reserved_tokens,
                "uncertain_tokens": job.uncertain_tokens,
                "actual_cost_usd": round(job.actual_cost_usd, 6),
                "reserved_cost_usd": round(job.reserved_cost_usd, 6),
                "uncertain_cost_usd": round(job.uncertain_cost_usd, 6),
                "created_at": job.created_at.isoformat(),
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "completed_at": job.completed_at.isoformat() if job.completed_at else None,
                "elapsed_seconds": _elapsed_seconds(job),
                "failed_branches": failed_branches,
            }

            contract = TaskResultContract(
                job_id=job.id,
                status=job.status,
                execution_mode=job.mode,
                is_partial=is_partial,
                final_answer=safe_answer,
                verified_findings=sanitize_json_payload(verified_findings, secrets_list),
                evidence_sources=sanitize_json_payload(evidence_sources, secrets_list),
                unverified_claims=[redact_secrets(u, secrets_list) for u in unverified_claims],
                removed_claims_count=removed_count,
                missing_gaps=[redact_secrets(g, secrets_list) for g in missing_gaps],
                verification_metrics=metrics_dict,
                budget_and_timings=sanitize_json_payload(budget_and_timings, secrets_list),
            )
            if session.in_transaction():
                await session.rollback()
            return contract.model_dump(mode="json")

    async def get_task_trace(self, job_id: str) -> dict[str, Any]:
        """Return sanitized DAG nodes, claim revisions, messages, events, and ledger rows."""
        jid = validate_job_id(job_id)
        secrets_list = self._settings.active_secrets()

        async with self._sf() as session:
            job = await session.get(Job, jid)
            if job is None:
                raise TaskNotFoundError("Task not found for the supplied job_id.")

            nodes = (
                await session.execute(
                    select(TaskNode).where(TaskNode.job_id == jid).order_by(TaskNode.created_at)
                )
            ).scalars().all()
            claims = (
                await session.execute(
                    select(Claim).where(Claim.job_id == jid).order_by(Claim.created_at)
                )
            ).scalars().all()
            revisions = (
                await session.execute(
                    select(ClaimRevision)
                    .where(ClaimRevision.job_id == jid)
                    .order_by(ClaimRevision.created_at, ClaimRevision.attempt_no)
                )
            ).scalars().all()
            messages = (
                await session.execute(
                    select(AgentMessage)
                    .where(AgentMessage.job_id == jid)
                    .order_by(AgentMessage.created_at)
                )
            ).scalars().all()
            events = (
                await session.execute(
                    select(JobEvent).where(JobEvent.job_id == jid).order_by(JobEvent.id)
                )
            ).scalars().all()
            ledger = list(
                (
                    await session.execute(
                        select(ProviderUsageLedger)
                        .where(ProviderUsageLedger.job_id == jid)
                        .order_by(ProviderUsageLedger.created_at)
                    )
                )
                .scalars()
                .all()
            )
            stop_active = await is_emergency_stop_active(session, self._settings)

            claim_by_id = {c.id: c for c in claims}
            latest_rev_by_claim: dict[str, ClaimRevision] = {}
            for rev in revisions:
                latest_rev_by_claim[rev.claim_id] = rev

            plan_summary: dict[str, Any] | None = None
            node_started_at: dict[str, Any] = {}
            for ev in events:
                meta = ev.metadata_json if isinstance(ev.metadata_json, dict) else {}
                if ev.event_type == "NODE_STARTED":
                    nid_meta = meta.get("node_id")
                    if isinstance(nid_meta, str) and nid_meta:
                        node_started_at[nid_meta] = ev.created_at
                elif ev.event_type == "PIPELINE_PLAN_CHECKPOINT" and isinstance(
                    meta.get("plan"), dict
                ):
                    raw_plan = meta["plan"]
                    triage = (
                        raw_plan.get("triage") if isinstance(raw_plan.get("triage"), dict) else {}
                    )
                    raw_nodes = raw_plan.get("nodes")
                    plan_nodes = raw_nodes if isinstance(raw_nodes, list) else []
                    plan_summary = {
                        "summary": redact_secrets(
                            str(raw_plan.get("plan_summary") or ""), secrets_list
                        ),
                        "complexity": str(triage.get("complexity") or ""),
                        "rationale": redact_secrets(
                            str(triage.get("rationale") or ""), secrets_list
                        ),
                        "suggested_roles": [
                            str(r) for r in (triage.get("suggested_roles") or [])
                        ],
                        "planned_node_count": len(plan_nodes),
                    }

            ledger_tokens_by_task: dict[str, int] = {}
            for entry in ledger:
                if entry.task_id:
                    ledger_tokens_by_task[entry.task_id] = (
                        ledger_tokens_by_task.get(entry.task_id, 0)
                        + int(entry.actual_tokens or 0)
                        + int(entry.uncertain_tokens or 0)
                    )

            failure_summary, retry_info = _build_failure_and_retry_summary(
                job=job,
                nodes=list(nodes),
                events=list(events),
                ledger=ledger,
                circuit_status=self._get_circuit_status(),
                emergency_stop=stop_active,
                settings=self._settings,
                secrets_list=secrets_list,
            )

            trace_nodes: list[dict[str, Any]] = []
            for n in nodes:
                spec_dict = n.spec_json if isinstance(n.spec_json, dict) else {}
                logical_id = str(spec_dict.get("logical_node_id") or n.id)
                raw_spec = spec_dict.get("specialist")
                specialist_meta: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
                raw_comp = spec_dict.get("completed_output")
                comp_out: dict[str, Any] = raw_comp if isinstance(raw_comp, dict) else {}
                started_ts = node_started_at.get(logical_id)
                duration_sec: float | None = None
                if n.completed_at is not None:
                    base_start = started_ts or n.created_at
                    duration_sec = round(max(0.0, (n.completed_at - base_start).total_seconds()), 3)
                tok_val = (
                    int(comp_out["tokens_used"])
                    if "tokens_used" in comp_out and comp_out["tokens_used"] is not None
                    else ledger_tokens_by_task.get(n.id)
                )
                trace_nodes.append(
                    {
                        "node_id": logical_id,
                        "db_node_id": n.id,
                        "role_title": n.role_title,
                        "status": n.status,
                        "depends_on": list(n.depends_on_json or []),
                        "reassigned_from": n.reassigned_from,
                        "attempt_count": n.attempt_count,
                        "summary": redact_secrets(n.output_summary or "", secrets_list)[:400],
                        "objective": redact_secrets(
                            str(specialist_meta.get("objective") or ""), secrets_list
                        )[:400],
                        "allowed_tools": list(specialist_meta.get("allowed_tools") or []),
                        "expected_claims": [
                            redact_secrets(str(ec), secrets_list)
                            for ec in (specialist_meta.get("expected_claims") or [])
                        ],
                        "steps_used": comp_out.get("steps_used"),
                        "tokens_used": tok_val,
                        "tool_traces": sanitize_json_payload(
                            list(comp_out.get("tool_traces") or [])[:12], secrets_list
                        ),
                        "evidence_gaps": [
                            redact_secrets(str(eg), secrets_list)
                            for eg in (comp_out.get("evidence_gaps") or [])
                        ],
                        "created_at": n.created_at.isoformat(),
                        "started_at": started_ts.isoformat() if started_ts else None,
                        "completed_at": n.completed_at.isoformat() if n.completed_at else None,
                        "duration_seconds": duration_sec,
                    }
                )

            trace_payload: dict[str, Any] = {
                "job_id": job.id,
                "status": job.status,
                "mode": job.mode,
                "is_terminal": job.status in TERMINAL_JOB_STATUSES,
                "attempt_count": job.attempt_count,
                "plan_summary": plan_summary,
                "timings": {
                    "created_at": job.created_at.isoformat(),
                    "started_at": job.started_at.isoformat() if job.started_at else None,
                    "completed_at": job.completed_at.isoformat() if job.completed_at else None,
                    "elapsed_seconds": _elapsed_seconds(job),
                },
                "budget": {
                    "budget_tokens_limit": job.budget_tokens,
                    "budget_usd_limit": job.budget_usd,
                    "actual_tokens": job.actual_tokens,
                    "reserved_tokens": job.reserved_tokens,
                    "uncertain_tokens": job.uncertain_tokens,
                    "actual_cost_usd": round(job.actual_cost_usd, 6),
                    "reserved_cost_usd": round(job.reserved_cost_usd, 6),
                    "uncertain_cost_usd": round(job.uncertain_cost_usd, 6),
                },
                "failure_summary": failure_summary,
                "retry_info": retry_info,
                "nodes": trace_nodes,
                "claims": [
                    {
                        "claim_id": c.id,
                        "task_id": c.task_id,
                        "author_agent": c.author_agent,
                        "claim_type": c.claim_type,
                        "evidence_classification": _classify_evidence_type(c.claim_type),
                        "status": c.status,
                        "revision_count": c.revision_count,
                        "claim_text": redact_secrets(c.claim_text, secrets_list),
                        "source_ids": list((c.support_payload_json or {}).get("source_ids") or []),
                        "expression": (c.support_payload_json or {}).get("expression"),
                        "deterministic_check_passed": (
                            latest_rev_by_claim[c.id].deterministic_check_passed
                            if c.id in latest_rev_by_claim
                            else None
                        ),
                        "latest_reviewer_notes": redact_secrets(
                            latest_rev_by_claim[c.id].reviewer_notes or "", secrets_list
                        )
                        if c.id in latest_rev_by_claim
                        else "",
                        "created_at": c.created_at.isoformat(),
                    }
                    for c in claims
                ],
                "claim_revisions": [
                    {
                        "revision_id": r.id,
                        "claim_id": r.claim_id,
                        "task_id": (
                            claim_by_id[r.claim_id].task_id if r.claim_id in claim_by_id else None
                        ),
                        "author_agent": (
                            claim_by_id[r.claim_id].author_agent
                            if r.claim_id in claim_by_id
                            else ""
                        ),
                        "claim_type": (
                            claim_by_id[r.claim_id].claim_type
                            if r.claim_id in claim_by_id
                            else "REASONED"
                        ),
                        "evidence_classification": _classify_evidence_type(
                            claim_by_id[r.claim_id].claim_type
                            if r.claim_id in claim_by_id
                            else "REASONED"
                        ),
                        "attempt_no": r.attempt_no,
                        "verdict": r.verdict,
                        "deterministic_check_passed": r.deterministic_check_passed,
                        "claim_text_snapshot": redact_secrets(
                            r.claim_text_snapshot, secrets_list
                        ),
                        "reviewer_notes": redact_secrets(r.reviewer_notes or "", secrets_list),
                        "created_at": r.created_at.isoformat(),
                    }
                    for r in revisions
                ],
                "messages": [
                    {
                        "message_id": m.id,
                        "task_id": m.task_id,
                        "sender": m.sender,
                        "recipient": m.recipient,
                        "message_type": m.message_type,
                        "content": redact_secrets(m.content, secrets_list)[:400],
                        "evidence_refs": list(m.evidence_refs_json or []),
                        "created_at": m.created_at.isoformat(),
                    }
                    for m in messages
                ],
                "events": [
                    {
                        "event_id": e.id,
                        "event_type": e.event_type,
                        "node_id": (
                            (e.metadata_json or {}).get("node_id")
                            or (e.metadata_json or {}).get("failed_node_id")
                            if isinstance(e.metadata_json, dict)
                            else None
                        ),
                        "message": redact_secrets(e.message, secrets_list),
                        "created_at": e.created_at.isoformat(),
                    }
                    for e in events
                ],
                "usage_ledger": [
                    {
                        "call_id": entry.call_id,
                        "task_id": entry.task_id,
                        "provider": entry.provider,
                        "model": entry.model,
                        "outcome": entry.outcome,
                        "error_category": entry.error_category,
                        "error_message": redact_secrets(entry.error_message or "", secrets_list)[
                            :240
                        ]
                        if entry.error_message
                        else "",
                        "actual_tokens": entry.actual_tokens,
                        "uncertain_tokens": entry.uncertain_tokens,
                        "actual_cost_usd": round(entry.actual_cost_usd, 6),
                        "uncertain_cost_usd": round(entry.uncertain_cost_usd, 6),
                        "created_at": entry.created_at.isoformat(),
                        "completed_at": entry.completed_at.isoformat()
                        if entry.completed_at
                        else None,
                    }
                    for entry in ledger
                ],
            }
            if session.in_transaction():
                await session.rollback()
            return dict(sanitize_json_payload(trace_payload, secrets_list))

    async def compare_runs(
        self,
        *,
        multi_agent_job_id: str,
        single_agent_job_id: str,
    ) -> dict[str, Any]:
        """Compare multi-agent verified orchestration vs SingleAgentBaseline parity metrics."""
        ma_id = validate_job_id(multi_agent_job_id)
        sa_id = validate_job_id(single_agent_job_id)

        async with self._sf() as session:
            ma_job = await session.get(Job, ma_id)
            sa_job = await session.get(Job, sa_id)
            if ma_job is None or sa_job is None:
                raise TaskNotFoundError("One or both requested tasks were not found.")

            async def _load_run(job_obj: Job) -> RunMetricsSummary:
                ev = (
                    await session.execute(
                        select(JobEvent)
                        .where(
                            JobEvent.job_id == job_obj.id,
                            JobEvent.event_type == "PIPELINE_SYNTHESIS_CHECKPOINT",
                        )
                        .order_by(JobEvent.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                synth = None
                if ev is not None and isinstance(ev.metadata_json, dict):
                    raw_rep = ev.metadata_json.get("report")
                    if isinstance(raw_rep, dict):
                        synth = JobSynthesisResult.model_validate(raw_rep)
                cls = list(
                    (await session.execute(select(Claim).where(Claim.job_id == job_obj.id)))
                    .scalars()
                    .all()
                )
                srcs = await self._source_store.list_sources_for_job(
                    session, job_id=job_obj.id, limit=200
                )
                return compute_run_summary(
                    job=job_obj, synthesis=synth, claims=cls, sources_count=len(srcs)
                )

            ma_sum = await _load_run(ma_job)
            sa_sum = await _load_run(sa_job)
            if session.in_transaction():
                await session.rollback()

        latency_delta: float | None = None
        if ma_sum.elapsed_seconds is not None and sa_sum.elapsed_seconds is not None:
            latency_delta = round(ma_sum.elapsed_seconds - sa_sum.elapsed_seconds, 3)

        comparison = CompareRunsResponse(
            multi_agent=ma_sum,
            single_agent=sa_sum,
            comparison_summary={
                "verified_findings_delta": (
                    ma_sum.verified_findings_count - sa_sum.verified_findings_count
                ),
                "unverified_claims_delta": (
                    ma_sum.unverified_claims_count - sa_sum.unverified_claims_count
                ),
                "evidence_sources_delta": (
                    ma_sum.evidence_sources_count - sa_sum.evidence_sources_count
                ),
                "tokens_delta": ma_sum.total_tokens - sa_sum.total_tokens,
                "cost_delta_usd": round(ma_sum.total_cost_usd - sa_sum.total_cost_usd, 6),
                "elapsed_seconds_delta": latency_delta,
                "notes": (
                    "Multi-agent runs pass claims through isolated 3-way verification whereas "
                    "SingleAgentBaseline records self-reported claims unverified on shared tools."
                ),
            },
        )
        return comparison.model_dump(mode="json")

    async def get_dashboard_overview(self) -> dict[str, Any]:
        """Return safe aggregated runtime, worker, provider, budget, and queue overview."""
        active_model = (
            self._settings.oss_model
            if self._settings.llm_provider == "openai_compatible"
            else self._settings.gemini_model
        )
        if self._settings.llm_provider == "gemini":
            provider_configured = bool(
                self._settings.gemini_api_key
                and self._settings.gemini_api_key.get_secret_value().strip()
            )
        else:
            provider_configured = bool(
                self._settings.oss_base_url and self._settings.oss_base_url.strip()
            )

        web_search_enabled = bool(
            self._settings.tavily_api_key
            and self._settings.tavily_api_key.get_secret_value().strip()
        )

        db_ok = True
        stop_active = bool(self._settings.emergency_stop)
        rolling_tokens = 0
        rolling_cost = 0.0
        last_ledger_outcome: str | None = None
        last_ledger_error_category: str | None = None
        queue_counts = {
            "queued": 0,
            "active": 0,
            "completed": 0,
            "partial": 0,
            "failed": 0,
            "interrupted": 0,
            "total": 0,
        }

        try:
            async with self._sf() as session:
                stop_active = await is_emergency_stop_active(session, self._settings)
                rolling = await self._budget.get_rolling_24h_summary(session)
                rolling_tokens = rolling.total_tokens
                rolling_cost = round(rolling.total_cost_usd, 6)

                grouped = (
                    await session.execute(
                        select(Job.status, func.count(Job.id)).group_by(Job.status)
                    )
                ).all()
                for st_val, cnt in grouped:
                    cnt_i = int(cnt)
                    queue_counts["total"] += cnt_i
                    if st_val == JobStatus.QUEUED.value:
                        queue_counts["queued"] += cnt_i
                    elif st_val in ACTIVE_JOB_STATUSES:
                        queue_counts["active"] += cnt_i
                    elif st_val == JobStatus.COMPLETED.value:
                        queue_counts["completed"] += cnt_i
                    elif st_val == JobStatus.PARTIAL.value:
                        queue_counts["partial"] += cnt_i
                    elif st_val == JobStatus.FAILED.value:
                        queue_counts["failed"] += cnt_i
                    elif st_val == JobStatus.INTERRUPTED.value:
                        queue_counts["interrupted"] += cnt_i

                latest_ledger = (
                    await session.execute(
                        select(ProviderUsageLedger)
                        .where(ProviderUsageLedger.outcome != CallOutcome.PENDING_DISPATCH.value)
                        .order_by(
                            ProviderUsageLedger.completed_at.desc(),
                            ProviderUsageLedger.created_at.desc(),
                            ProviderUsageLedger.call_id.desc(),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if latest_ledger is not None:
                    last_ledger_outcome = latest_ledger.outcome
                    last_ledger_error_category = latest_ledger.error_category

                if session.in_transaction():
                    await session.rollback()
        except Exception:
            db_ok = False

        circuit_status = self._get_circuit_status()
        circuit_open = bool(circuit_status.get("is_open", False))
        cooldown_sec = round(float(circuit_status.get("cooldown_remaining_seconds", 0.0) or 0.0), 1)

        worker_running = (
            bool(self._worker_running_fn())
            if self._worker_running_fn is not None
            else bool(self._settings.enable_background_worker)
        )
        if not self._settings.enable_background_worker:
            worker_status = "disabled"
        elif not db_ok:
            worker_status = "blocked"
        elif stop_active:
            worker_status = "halted"
        elif not worker_running:
            worker_status = "stopped"
        else:
            worker_status = "active"

        if not provider_configured:
            provider_status = "unconfigured"
        elif circuit_open:
            provider_status = "circuit_open"
        elif last_ledger_outcome is not None and last_ledger_outcome != CallOutcome.SUCCEEDED.value:
            if last_ledger_error_category == FailureCategory.AUTH_OR_PERMISSION.value:
                provider_status = "error"
            else:
                provider_status = "degraded"
        elif last_ledger_outcome == CallOutcome.SUCCEEDED.value:
            provider_status = "ready"
        else:
            provider_status = "configured"

        return {
            "identity": {
                "name": APP_NAME,
                "tagline": "A team of agents that has to show its evidence.",
                "version": APP_VERSION,
                "milestone": MILESTONE_ID,
                "mcp_endpoint": "/mcp",
            },
            "health": {
                "status": "unavailable" if not db_ok else ("degraded" if stop_active else "ready"),
                "database": "ok" if db_ok else "unavailable",
                "emergency_stop": stop_active,
            },
            "worker": {
                "enabled": self._settings.enable_background_worker,
                "running": worker_running,
                "status": worker_status,
                "max_active_jobs": self._settings.max_active_jobs,
                "max_queued_jobs": self._settings.max_queued_jobs,
                "max_concurrent_specialists": self._settings.max_concurrent_specialists,
                "poll_interval_seconds": self._settings.worker_poll_interval_seconds,
                "lease_seconds": self._settings.worker_lease_seconds,
            },
            "provider": {
                "name": self._settings.llm_provider,
                "model": active_model,
                "configured": provider_configured,
                "status": provider_status,
                "circuit_open": circuit_open,
                "cooldown_remaining_seconds": cooldown_sec,
                "last_outcome": last_ledger_outcome,
                "last_error_category": last_ledger_error_category,
                "web_search_enabled": web_search_enabled,
            },
            "budget": {
                "rolling_24h_tokens_used_or_reserved": rolling_tokens,
                "rolling_24h_tokens_limit": self._settings.global_24h_budget_tokens,
                "rolling_24h_estimated_cost_usd": rolling_cost,
                "rolling_24h_cost_limit_usd": self._settings.global_24h_budget_usd,
                "default_job_budget_tokens": self._settings.default_job_budget_tokens,
                "default_job_budget_usd": self._settings.default_job_budget_usd,
            },
            "queue_counts": queue_counts,
        }

    async def get_task_summaries(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Hydrate sanitized summaries ONLY for caller-supplied valid CSPRNG job IDs."""
        valid_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in job_ids[:20]:
            cleaned = raw_id.strip()
            if JOB_ID_RE.fullmatch(cleaned) and cleaned not in seen:
                seen.add(cleaned)
                valid_ids.append(cleaned)
        if not valid_ids:
            return []

        secrets_list = self._settings.active_secrets()
        items: list[dict[str, Any]] = []
        async with self._sf() as session:
            jobs_rows = (
                await session.execute(select(Job).where(Job.id.in_(valid_ids)))
            ).scalars().all()
            by_id = {j.id: j for j in jobs_rows}

            for jid in valid_ids:
                job = by_id.get(jid)
                if job is None:
                    continue
                ev = (
                    await session.execute(
                        select(JobEvent)
                        .where(
                            JobEvent.job_id == jid,
                            JobEvent.event_type == "PIPELINE_SYNTHESIS_CHECKPOINT",
                        )
                        .order_by(JobEvent.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                synth = None
                if ev is not None and isinstance(ev.metadata_json, dict):
                    raw_rep = ev.metadata_json.get("report")
                    if isinstance(raw_rep, dict):
                        synth = JobSynthesisResult.model_validate(raw_rep)
                claims = list(
                    (await session.execute(select(Claim).where(Claim.job_id == jid)))
                    .scalars()
                    .all()
                )
                srcs = await self._source_store.list_sources_for_job(session, job_id=jid, limit=200)
                summary = compute_run_summary(
                    job=job, synthesis=synth, claims=claims, sources_count=len(srcs)
                ).model_dump(mode="json")
                prompt_clean = redact_secrets(job.prompt.strip(), secrets_list)
                summary["prompt_preview"] = (
                    f"{prompt_clean[:137]}..." if len(prompt_clean) > 140 else prompt_clean
                )
                summary["is_terminal"] = job.status in TERMINAL_JOB_STATUSES
                summary["attempt_count"] = job.attempt_count
                summary["created_at"] = job.created_at.isoformat()
                summary["completed_at"] = (
                    job.completed_at.isoformat() if job.completed_at else None
                )
                items.append(summary)
            if session.in_transaction():
                await session.rollback()
        return items
