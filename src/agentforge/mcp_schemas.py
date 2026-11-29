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

