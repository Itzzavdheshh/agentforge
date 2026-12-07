"""Modular LLMProvider interface and provider-agnostic request/response contracts."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.storage.enums import CallOutcome, FailureCategory


class PreDispatchLocalError(RuntimeError):
    """Raised ONLY when failure occurred locally before any request left the client."""


class ProviderCallError(RuntimeError):
    """Structured error surfacing outcome, billing classification, and retryability."""

    def __init__(
        self,
        message: str,
        *,
        outcome: CallOutcome,
        category: FailureCategory,
        retryable: bool = False,
        retry_after_seconds: float | None = None,
        call_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.category = category
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.call_id = call_id


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """Provider-agnostic text or structured generation request."""

    prompt: str
    system_instruction: str | None = None
    model: str | None = None
    max_output_tokens: int = 1024
    temperature: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def estimate_tokens(self) -> int:
        """Conservative worst-case token estimate used for pre-dispatch budget reservation."""
        input_chars = len(self.prompt) + len(self.system_instruction or "")
        estimated_input = max(1, (input_chars + 3) // 4)
        return estimated_input + max(1, self.max_output_tokens)

    def compute_hash(self, model_name: str, schema_name: str = "") -> str:
        """Deterministic SHA-256 request fingerprint for ledger auditing."""
        canonical = json.dumps(
            {
                "model": model_name,
                "system": self.system_instruction or "",
                "prompt": self.prompt,
                "max_output_tokens": self.max_output_tokens,
                "temperature": self.temperature,
                "schema": schema_name,
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class LLMResponse[ModelT: BaseModel]:
    """Provider-agnostic generation response carrying audited token and cost metadata."""

    text: str
    parsed: ModelT | None
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    provider: str
    model: str
    call_id: str
    latency_ms: float
    is_estimated_cost: bool = True


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    """Non-sensitive provider readiness summary."""

    healthy: bool
    provider: str
    model: str
    detail: str


class LLMProvider(ABC):
    """Common interface enabling Gemini first and pluggable future providers later."""

    provider_name: str

    @abstractmethod
    async def complete_text(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        request: LLMRequest,
    ) -> LLMResponse[BaseModel]:
        """Generate an unstructured text completion under atomic budget reservations."""

    @abstractmethod
    async def complete_structured[ModelT: BaseModel](
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        request: LLMRequest,
        response_schema: type[ModelT],
    ) -> LLMResponse[ModelT]:
        """Generate a schema-validated Pydantic completion under atomic budget reservations."""

    @abstractmethod
    async def health_check(self) -> ProviderHealth:
        """Verify provider configuration/circuit state without consuming generation tokens."""

    def circuit_status(self) -> dict[str, Any]:
        """Return non-sensitive circuit breaker status snapshot if supported."""
        return {
            "is_open": False,
            "cooldown_remaining_seconds": 0.0,
            "consecutive_failures": 0,
            "failure_threshold": 0,
        }
