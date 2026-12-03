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


