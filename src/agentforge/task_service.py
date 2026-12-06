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

    async def get_task_result(self, job_id: str) -> dict[str, Any]:
        """Return the strict 12-field verified research & baseline output contract."""
        jid = validate_job_id(job_id)
        secrets_list = self._settings.active_secrets()

        async with self._sf() as session:
            job = await session.get(Job, jid)
            if job is None:
                raise TaskNotFoundError("Task not found for the supplied job_id.")

            synth_event = (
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
            nodes = (
                await session.execute(select(TaskNode).where(TaskNode.job_id == jid))
            ).scalars().all()
            sources = await self._source_store.list_sources_for_job(session, job_id=jid, limit=200)

            if synthesis is not None:
                verified_findings = [
                    f.model_dump(mode="json") for f in synthesis.verified_findings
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
                    VerifiedFindingItem(
                        claim_id=c.id,
                        author_agent=c.author_agent,
                        claim_type=c.claim_type,
                        statement=redact_secrets(c.claim_text, secrets_list),
                        source_ids=list((c.support_payload_json or {}).get("source_ids") or []),
                        expression=(c.support_payload_json or {}).get("expression"),
                    ).model_dump(mode="json")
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
            ledger = (
                await session.execute(
                    select(ProviderUsageLedger)
                    .where(ProviderUsageLedger.job_id == jid)
                    .order_by(ProviderUsageLedger.created_at)
                )
            ).scalars().all()

            trace_payload: dict[str, Any] = {
                "job_id": job.id,
                "status": job.status,
                "mode": job.mode,
                "nodes": [
                    {
                        "node_id": str((n.spec_json or {}).get("logical_node_id") or n.id),
                        "role_title": n.role_title,
                        "status": n.status,
                        "depends_on": list(n.depends_on_json or []),
                        "reassigned_from": n.reassigned_from,
                        "attempt_count": n.attempt_count,
                        "summary": redact_secrets(n.output_summary or "", secrets_list)[:400],
                    }
                    for n in nodes
                ],
                "claims": [
                    {
                        "claim_id": c.id,
                        "author_agent": c.author_agent,
                        "claim_type": c.claim_type,
                        "status": c.status,
                        "revision_count": c.revision_count,
                        "claim_text": redact_secrets(c.claim_text, secrets_list),
                    }
                    for c in claims
                ],
                "claim_revisions": [
                    {
                        "revision_id": r.id,
                        "claim_id": r.claim_id,
                        "attempt_no": r.attempt_no,
                        "verdict": r.verdict,
                        "deterministic_check_passed": r.deterministic_check_passed,
                        "reviewer_notes": redact_secrets(r.reviewer_notes or "", secrets_list),
                    }
                    for r in revisions
                ],
                "messages": [
                    {
                        "message_id": m.id,
                        "sender": m.sender,
                        "recipient": m.recipient,
                        "message_type": m.message_type,
                        "content": redact_secrets(m.content, secrets_list)[:400],
                        "evidence_refs": list(m.evidence_refs_json or []),
                    }
                    for m in messages
                ],
                "events": [
                    {
                        "event_type": e.event_type,
                        "message": redact_secrets(e.message, secrets_list),
                        "created_at": e.created_at.isoformat(),
                    }
                    for e in events
                ],
                "usage_ledger": [
                    {
                        "call_id": entry.call_id,
                        "provider": entry.provider,
                        "model": entry.model,
                        "outcome": entry.outcome,
                        "actual_tokens": entry.actual_tokens,
                        "uncertain_tokens": entry.uncertain_tokens,
                        "actual_cost_usd": round(entry.actual_cost_usd, 6),
                        "uncertain_cost_usd": round(entry.uncertain_cost_usd, 6),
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
                if session.in_transaction():
                    await session.rollback()
        except Exception:
            db_ok = False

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
