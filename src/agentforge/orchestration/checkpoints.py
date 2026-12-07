"""Durable stage-checkpoint persistence and structured report contracts for M6 pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import Settings, redact_secrets
from agentforge.orchestration.schemas import (
    SpecialistOutput,
    TaskDAGPlan,
    make_task_node_db_id,
)
from agentforge.storage.db import begin_write_transaction
from agentforge.storage.enums import CallOutcome, TaskNodeStatus
from agentforge.storage.models import JobEvent, ProviderUsageLedger, TaskNode, utc_now
from agentforge.verification.schemas import VerificationMetricsSnapshot, VerificationReport


class VerifiedFindingItem(BaseModel):
    """Confirmed finding strictly backed by a VERIFIED claim."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    author_agent: str
    claim_type: str
    statement: str
    source_ids: list[str] = Field(default_factory=list)
    expression: str | None = None
    verification_status: str = "VERIFIED"
    evidence_classification: str = ""
    checker_notes: str = ""
    deterministic_check_passed: bool | None = None
    source_attributions: list[dict[str, Any]] = Field(default_factory=list)


class EvidenceSourceRef(BaseModel):
    """Sanitized citation metadata resolved from job-scoped SourceStore."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    url: str
    title: str | None = None
    content_hash: str


class JobSynthesisResult(BaseModel):
    """Complete evidence-linked final or PARTIAL synthesis artifact persisted for M6/M7."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: Literal["COMPLETED", "PARTIAL"]
    executive_summary: str
    verified_findings: list[VerifiedFindingItem] = Field(default_factory=list)
    evidence_sources: list[EvidenceSourceRef] = Field(default_factory=list)
    unverified_claims: list[str] = Field(default_factory=list)
    removed_claims_count: int = 0
    failed_branches: dict[str, str] = Field(default_factory=dict)
    missing_gaps: list[str] = Field(default_factory=list)
    is_partial: bool = False
    uncertain_provider_calls: int = 0
    verification_metrics: VerificationMetricsSnapshot = Field(
        default_factory=VerificationMetricsSnapshot
    )
    rendered_answer: str = ""


@dataclass(slots=True)
class PipelineCheckpointState:
    """Reconstructed durable execution snapshot for crash-resumed M6 jobs."""

    plan: TaskDAGPlan | None = None
    completed_outputs: dict[str, SpecialistOutput] = field(default_factory=dict)
    existing_logical_node_ids: set[str] = field(default_factory=set)
    verification_report: VerificationReport | None = None
    synthesis_result: JobSynthesisResult | None = None
    uncertain_provider_calls: int = 0


def render_synthesis_markdown(result: JobSynthesisResult) -> str:
    """Render readable evidence-linked Markdown report from structured synthesis state."""
    lines: list[str] = [result.executive_summary.strip(), ""]
    if result.verified_findings:
        lines.append("## Verified Findings")
        for idx, item in enumerate(result.verified_findings, start=1):
            cites = f" [sources: {', '.join(item.source_ids)}]" if item.source_ids else ""
            expr_note = f" [expr: {item.expression}]" if item.expression else ""
            lines.append(
                f"{idx}. ({item.claim_type}) {item.statement}{cites}{expr_note}"
            )
        lines.append("")

    if result.evidence_sources:
        lines.append("## Cited Sources")
        for src in result.evidence_sources:
            label = f" — {src.title}" if src.title else ""
            lines.append(
                f"- `{src.source_id}`: {src.url}{label} (`sha256:{src.content_hash[:12]}`)"
            )
        lines.append("")

    if result.missing_gaps or result.unverified_claims or result.removed_claims_count > 0:
        lines.append("## Unresolved Gaps & Verification Exclusions")
        for gap in result.missing_gaps:
            lines.append(f"- {gap}")
        for unv in result.unverified_claims:
            lines.append(f"- [UNVERIFIED] {unv}")
        if result.removed_claims_count > 0:
            lines.append(
                f"- Excluded {result.removed_claims_count} removed claim(s) that failed "
                "deterministic or citation checks."
            )
    return "\n".join(lines).strip()


def sanitize_json_payload(payload: Any, secrets: list[str]) -> Any:
    """Recursively redact secrets across serialized JSON structures."""
    if isinstance(payload, str):
        return redact_secrets(payload, secrets)
    if isinstance(payload, list):
        return [sanitize_json_payload(v, secrets) for v in payload]
    if isinstance(payload, dict):
        return {str(k): sanitize_json_payload(v, secrets) for k, v in payload.items()}
    return payload


async def save_plan_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: str,
    plan: TaskDAGPlan,
    settings: Settings,
    event_message: str = "Saved TaskDAGPlan checkpoint",
) -> None:
    """Persist validated TaskDAGPlan snapshot onto JobEvent timeline."""
    payload = sanitize_json_payload(plan.model_dump(mode="json"), settings.active_secrets())
    async with session_factory() as session, begin_write_transaction(session):
        session.add(
            JobEvent(
                job_id=job_id,
                event_type="PIPELINE_PLAN_CHECKPOINT",
                message=event_message,
                metadata_json={"plan": payload},
                created_at=utc_now(),
            )
        )


async def save_verification_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: str,
    report: VerificationReport,
    settings: Settings,
) -> None:
    """Persist completed VerificationReport snapshot onto JobEvent timeline."""
    payload = sanitize_json_payload(report.model_dump(mode="json"), settings.active_secrets())
    async with session_factory() as session, begin_write_transaction(session):
        session.add(
            JobEvent(
                job_id=job_id,
                event_type="PIPELINE_VERIFICATION_CHECKPOINT",
                message=(
                    f"Verified claims checkpoint ({report.metrics.verified_count}/"
                    f"{report.metrics.total_claims} VERIFIED)"
                ),
                metadata_json={"report": payload},
                created_at=utc_now(),
            )
        )


async def save_synthesis_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: str,
    result: JobSynthesisResult,
    settings: Settings,
) -> None:
    """Persist completed synthesis report onto JobEvent timeline."""
    payload = sanitize_json_payload(result.model_dump(mode="json"), settings.active_secrets())
    async with session_factory() as session, begin_write_transaction(session):
        session.add(
            JobEvent(
                job_id=job_id,
                event_type="PIPELINE_SYNTHESIS_CHECKPOINT",
                message=f"Synthesized terminal {result.status} report",
                metadata_json={"report": payload},
                created_at=utc_now(),
            )
        )


async def count_uncertain_calls(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: str,
) -> int:
    """Count unresolved billing-uncertain provider calls recorded against `job_id`."""
    async with session_factory() as session:
        count = int(
            (
                await session.execute(
                    select(func.count(ProviderUsageLedger.call_id)).where(
                        ProviderUsageLedger.job_id == job_id,
                        ProviderUsageLedger.outcome.in_(
                            (
                                CallOutcome.UNCERTAIN_OUTCOME.value,
                                CallOutcome.TIMEOUT_UNCERTAIN.value,
                            )
                        ),
                    )
                )
            ).scalar_one()
        )
        if session.in_transaction():
            await session.rollback()
        return count


async def load_checkpoint_state(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: str,
) -> PipelineCheckpointState:
    """Reconstruct latest saved plan, node outputs, verification, and synthesis snapshots."""
    state = PipelineCheckpointState()
    async with session_factory() as session:
        events = (
            await session.execute(
                select(JobEvent)
                .where(
                    JobEvent.job_id == job_id,
                    JobEvent.event_type.in_(
                        (
                            "PIPELINE_PLAN_CHECKPOINT",
                            "PIPELINE_VERIFICATION_CHECKPOINT",
                            "PIPELINE_SYNTHESIS_CHECKPOINT",
                            "JOB_RESUMED_REQUEUED",
                        )
                    ),
                )
                .order_by(JobEvent.id.asc())
            )
        ).scalars().all()

        latest_resume_id = max(
            (ev.id for ev in events if ev.event_type == "JOB_RESUMED_REQUEUED"),
            default=0,
        )
        for ev in events:
            meta = ev.metadata_json or {}
            if ev.event_type == "PIPELINE_PLAN_CHECKPOINT" and "plan" in meta:
                state.plan = TaskDAGPlan.model_validate(meta["plan"])
            elif (
                ev.event_type == "PIPELINE_VERIFICATION_CHECKPOINT"
                and "report" in meta
                and ev.id > latest_resume_id
            ):
                state.verification_report = VerificationReport.model_validate(meta["report"])
            elif (
                ev.event_type == "PIPELINE_SYNTHESIS_CHECKPOINT"
                and "report" in meta
                and ev.id > latest_resume_id
            ):
                state.synthesis_result = JobSynthesisResult.model_validate(meta["report"])

        nodes = (
            await session.execute(
                select(TaskNode)
                .where(TaskNode.job_id == job_id)
                .order_by(TaskNode.created_at.asc(), TaskNode.id.asc())
            )
        ).scalars().all()

        for node in nodes:
            spec = node.spec_json or {}
            logical_id = str(spec.get("logical_node_id") or "")
            if not logical_id and state.plan is not None:
                for cand in state.plan.nodes:
                    if make_task_node_db_id(job_id, cand.node_id) == node.id:
                        logical_id = cand.node_id
                        break
            if logical_id:
                state.existing_logical_node_ids.add(logical_id)
            if (
                node.status == TaskNodeStatus.COMPLETED.value
                and "completed_output" in spec
                and logical_id
            ):
                state.completed_outputs[logical_id] = SpecialistOutput.model_validate(
                    spec["completed_output"]
                )

        if session.in_transaction():
            await session.rollback()

    state.uncertain_provider_calls = await count_uncertain_calls(
        session_factory, job_id=job_id
    )
    return state
