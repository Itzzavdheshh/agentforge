"""Fail-closed report synthesis compiling VERIFIED findings and explicit PARTIAL gaps."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio.session import AsyncSession

from agentforge.config import Settings, redact_secrets
from agentforge.jobs.budget import BudgetExceededError, EmergencyStopError
from agentforge.llm.base import LLMProvider, LLMRequest, ProviderCallError
from agentforge.orchestration.checkpoints import (
    EvidenceSourceRef,
    JobSynthesisResult,
    VerifiedFindingItem,
    render_synthesis_markdown,
)
from agentforge.orchestration.dag import DAGExecutionResult
from agentforge.retrieval.store import SourceStore
from agentforge.storage.enums import ClaimStatus
from agentforge.verification.schemas import VerificationReport


class _SynthesisDraft(BaseModel):
    """Gemini-compatible structured narrative grounded ONLY on verified claims."""

    model_config = ConfigDict(extra="forbid")

    executive_summary: str = Field(..., min_length=1, max_length=3500)


class ReportSynthesizer:
    """Synthesizes final or PARTIAL reports strictly citing VERIFIED claims & honest gaps."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        llm: LLMProvider,
        source_store: SourceStore | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._llm = llm
        self._source_store = source_store or SourceStore(settings)

    async def synthesize(
        self,
        *,
        job_id: str,
        prompt: str,
        dag_result: DAGExecutionResult,
        verification_report: VerificationReport,
        uncertain_provider_calls: int = 0,
    ) -> JobSynthesisResult:
        """Compile verified claims, source links, and unresolved gaps cleanly into final output."""
        secrets = self._settings.active_secrets()

        verified_claims = [
            c for c in verification_report.claims if c.status == ClaimStatus.VERIFIED
        ]
        unverified_claims = [
            c for c in verification_report.claims if c.status == ClaimStatus.UNVERIFIED
        ]
        removed_claims = [
            c for c in verification_report.claims if c.status == ClaimStatus.REMOVED
        ]

        verified_findings = [
            VerifiedFindingItem(
                claim_id=c.claim_id,
                author_agent=c.author_agent,
                claim_type=c.claim_type.value,
                statement=redact_secrets(c.final_claim_text, secrets),
                source_ids=list(c.source_ids),
                expression=c.expression,
            )
            for c in verified_claims
        ]

        cited_source_ids = {
            sid
            for c in verified_claims
            for sid in c.source_ids
        }
        evidence_sources: list[EvidenceSourceRef] = []
        async with self._session_factory() as read_sess:
            all_job_sources = await self._source_store.list_sources_for_job(
                read_sess, job_id=job_id, limit=200
            )
            for src in all_job_sources:
                if cited_source_ids and src.id not in cited_source_ids:
                    continue
                if not cited_source_ids and not verified_claims:
                    continue
                evidence_sources.append(
                    EvidenceSourceRef(
                        source_id=src.id,
                        url=src.url,
                        title=src.title,
                        content_hash=src.content_hash,
                    )
                )
            if read_sess.in_transaction():
                await read_sess.rollback()

        missing_gaps: list[str] = []
        for nid, err in dag_result.failed_nodes.items():
            missing_gaps.append(
                f"Branch '{nid}' failed: {redact_secrets(err, secrets)[:300]}"
            )
        for nid in dag_result.cancelled_nodes:
            missing_gaps.append(f"Branch '{nid}' cancelled before completion.")
        for out in dag_result.completed_outputs.values():
            for gap in out.evidence_gaps:
                clean_gap = redact_secrets(gap.strip(), secrets)
                if clean_gap:
                    missing_gaps.append(f"[{out.role_title}] {clean_gap}")
        if uncertain_provider_calls > 0:
            missing_gaps.append(
                f"Recovered from {uncertain_provider_calls} billing-uncertain provider call(s); "
                "completed using persisted checkpoints."
            )

        unverified_notes = [
            redact_secrets(
                f"{c.author_agent}: {c.final_claim_text}"
                + (f" ({c.reviewer_notes[:160]})" if c.reviewer_notes else ""),
                secrets,
            )
            for c in unverified_claims
        ]

        has_branch_failures = bool(dag_result.failed_nodes) or bool(dag_result.cancelled_nodes)
        has_specialist_gaps = any(
            bool(out.evidence_gaps) for out in dag_result.completed_outputs.values()
        )
        all_claims_unverified = (
            verification_report.metrics.total_claims > 0 and len(verified_claims) == 0
        )
        is_partial = (
            dag_result.status == "PARTIAL"
            or has_branch_failures
            or has_specialist_gaps
            or all_claims_unverified
        )

        llm_findings_payload = [
            {
                "claim_id": f.claim_id,
                "author": f.author_agent,
                "type": f.claim_type,
                "statement": f.statement,
                "source_ids": f.source_ids,
            }
            for f in verified_findings
        ]
        branch_summaries_if_no_claims = [
            {
                "node_id": out.node_id,
                "role": out.role_title,
                "summary": redact_secrets(out.summary[:500], secrets),
            }
            for out in dag_result.completed_outputs.values()
        ]

        branch_context_json = json.dumps(
            branch_summaries_if_no_claims if not llm_findings_payload else [],
            ensure_ascii=True,
        )
        cited_sources_json = json.dumps(
            [s.model_dump(mode="json") for s in evidence_sources],
            ensure_ascii=True,
        )
        synthesis_req = LLMRequest(
            prompt=(
                f"User Request:\n{prompt.strip()}\n\n"
                f"Execution Status: {'PARTIAL' if is_partial else 'COMPLETED'}\n"
                f"VERIFIED Findings ONLY (do NOT cite unverified or removed claims as fact):\n"
                f"{json.dumps(llm_findings_payload, ensure_ascii=True)}\n\n"
                f"Branch Outputs Context (if no formal claims):\n"
                f"{branch_context_json}\n\n"
                f"Cited Sources:\n"
                f"{cited_sources_json}\n\n"
                f"Explicit Documented Gaps / Failed Branches:\n"
                f"{json.dumps(missing_gaps, ensure_ascii=True)}\n\n"
                f"Unverified Count: {len(unverified_notes)}; "
                f"Removed Count: {len(removed_claims)}.\n\n"
                "Write a concise, clear executive_summary strictly grounded on VERIFIED findings. "
                "If Execution Status is PARTIAL or Gaps exist, state explicitly what succeeded and "
                "what failed or remains missing."
            ),
            system_instruction=(
                "You are the AgentForge Final Report Synthesizer. Never mention REMOVED claims or "
                "invent facts outside VERIFIED findings. Disclose any PARTIAL gaps transparently."
            ),
            max_output_tokens=1024,
            temperature=0.0,
        )

        exec_summary: str
        try:
            async with self._session_factory() as llm_sess:
                res = await self._llm.complete_structured(
                    llm_sess,
                    job_id=job_id,
                    task_id=None,
                    request=synthesis_req,
                    response_schema=_SynthesisDraft,
                )
            assert res.parsed is not None
            exec_summary = redact_secrets(res.parsed.executive_summary, secrets)
        except (BudgetExceededError, ProviderCallError, EmergencyStopError) as exc:
            is_partial = True
            missing_gaps.append(
                "Final synthesis LLM call skipped due to resource/provider guardrail "
                f"({redact_secrets(str(exc), secrets)[:160]}); compiled deterministically."
            )
            if verified_findings:
                exec_summary = (
                    f"Partial evidence-backed summary compiled deterministically for request "
                    f"({len(verified_findings)} verified finding(s), "
                    f"{len(missing_gaps)} gap notice(s))."
                )
            elif dag_result.completed_outputs:
                fallback_parts = [
                    redact_secrets(out.summary[:240], secrets)
                    for out in dag_result.completed_outputs.values()
                ]
                exec_summary = (
                    "Partial execution summary (verification/synthesis interrupted): "
                    + " | ".join(fallback_parts)
                )[:1500]
            else:
                exec_summary = "No verified findings completed before resource/provider halt."

        terminal_status: Literal["COMPLETED", "PARTIAL"] = "PARTIAL" if is_partial else "COMPLETED"
        result = JobSynthesisResult(
            job_id=job_id,
            status=terminal_status,
            executive_summary=exec_summary,
            verified_findings=verified_findings,
            evidence_sources=evidence_sources,
            unverified_claims=unverified_notes,
            removed_claims_count=len(removed_claims),
            failed_branches=dict(dag_result.failed_nodes),
            missing_gaps=missing_gaps,
            is_partial=is_partial,
            uncertain_provider_calls=uncertain_provider_calls,
            verification_metrics=verification_report.metrics,
        )
        result.rendered_answer = render_synthesis_markdown(result)
        return result
