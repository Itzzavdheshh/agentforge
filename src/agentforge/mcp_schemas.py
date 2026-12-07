"""Typed Pydantic contracts for M7 public MCP task tools and strict 12-field output."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RunTaskReceipt(BaseModel):
    """Non-blocking prompt enqueue acknowledgment returned by run_task / run_single_agent."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: str
    mode: str
    deduplicated: bool
    created_at: str


class TaskStatusResponse(BaseModel):
    """Sanitized asynchronous progress snapshot returned by get_task_status."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: str
    mode: str
    attempt_count: int
    is_terminal: bool
    node_counts: dict[str, int] = Field(default_factory=dict)
    claim_counts: dict[str, int] = Field(default_factory=dict)
    uncertain_calls: int = 0
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    failure_summary: dict[str, Any] | None = None
    retry_info: dict[str, Any] | None = None


class TaskResultContract(BaseModel):
    """Strict 12-field verified research & baseline output contract returned by get_task_result."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: str
    execution_mode: str
    is_partial: bool
    final_answer: str | None = None
    verified_findings: list[dict[str, Any]] = Field(default_factory=list)
    evidence_sources: list[dict[str, Any]] = Field(default_factory=list)
    unverified_claims: list[str] = Field(default_factory=list)
    removed_claims_count: int = 0
    missing_gaps: list[str] = Field(default_factory=list)
    verification_metrics: dict[str, Any] = Field(default_factory=dict)
    budget_and_timings: dict[str, Any] = Field(default_factory=dict)


class RunMetricsSummary(BaseModel):
    """Comparable execution, verification, and resource summary for compare_runs."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: str
    mode: str
    is_partial: bool
    verified_findings_count: int
    unverified_claims_count: int
    removed_claims_count: int
    evidence_sources_count: int
    total_tokens: int
    total_cost_usd: float
    uncertain_tokens: int
    elapsed_seconds: float | None = None


class CompareRunsResponse(BaseModel):
    """Apples-to-apples comparison between multi-agent and single-agent runs."""

    model_config = ConfigDict(extra="forbid")

    multi_agent: RunMetricsSummary
    single_agent: RunMetricsSummary
    comparison_summary: dict[str, Any] = Field(default_factory=dict)
