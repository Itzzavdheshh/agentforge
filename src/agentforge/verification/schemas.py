"""Typed contracts for isolated 3-way claim verification and reviewer metrics."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentforge.storage.enums import ClaimStatus, ClaimType, VerificationVerdict


class ReviewerDecision(BaseModel):
    """Gemini-compatible verdict emitted by an isolated Sourced/Computed/Reasoned checker."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["VERIFIED", "NEEDS_REVISION", "UNVERIFIED", "REMOVED"]
    rationale: str = Field(..., min_length=3, max_length=1500)
    required_fix: str = ""
    disagreement_flag: bool = False
    conflict_with_claim_id: str | None = None


class ClaimRevisionDraft(BaseModel):
    """Gemini-compatible targeted claim revision proposal."""

    model_config = ConfigDict(extra="forbid")

    revised_claim_text: str = Field(..., min_length=3, max_length=2000)
    revised_expression: str | None = None
    source_ids: list[str] = Field(default_factory=list)
    unable_to_verify_note: str = ""


class CrossClaimConflictItem(BaseModel):
    """Single detected contradiction across two peer claims or within one specialist's claims."""

    model_config = ConfigDict(extra="forbid")

    claim_a_id: str
    claim_b_id: str
    is_contradiction: bool = True
    conflict_scope: Literal["SELF_CONTRADICTION", "CROSS_SPECIALIST"] = "CROSS_SPECIALIST"
    conflict_summary: str = Field(..., min_length=3, max_length=800)


class CrossClaimConflictResponse(BaseModel):
    """Gemini-compatible list of detected claim contradictions."""

    model_config = ConfigDict(extra="forbid")

    conflicts: list[CrossClaimConflictItem] = Field(default_factory=list)


class CheckerOutcome(BaseModel):
    """Normalized internal result from any 3-way checker."""

    model_config = ConfigDict(extra="forbid")

    verdict: VerificationVerdict
    deterministic_check_passed: bool | None = None
    reviewer_notes: str
    required_fix: str = ""
    disagreement_flag: bool = False
    conflict_with_claim_id: str | None = None


class VerifiedClaimRecord(BaseModel):
    """Final verified/unverified/removed claim summary persisted for synthesis and audit."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    task_id: str | None
    author_agent: str
    claim_type: ClaimType
    original_claim_text: str
    final_claim_text: str
    status: ClaimStatus
    revision_count: int
    deterministic_check_passed: bool | None = None
    disagreement_flag: bool = False
    conflict_with_claim_id: str | None = None
    reviewer_notes: str = ""
    source_ids: list[str] = Field(default_factory=list)
    expression: str | None = None


class VerificationMetricsSnapshot(BaseModel):
    """Aggregated verification, revision, and reviewer-disagreement telemetry."""

    model_config = ConfigDict(extra="forbid")

    total_claims: int = 0
    verified_count: int = 0
    unverified_count: int = 0
    removed_count: int = 0
    revisions_performed: int = 0
    disagreements_recorded: int = 0
    deterministic_math_failures: int = 0
    missing_citation_rejections: int = 0


class VerificationReport(BaseModel):
    """Complete job verification artifact returned by VerificationEngine."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    claims: list[VerifiedClaimRecord] = Field(default_factory=list)
    metrics: VerificationMetricsSnapshot = Field(default_factory=VerificationMetricsSnapshot)
