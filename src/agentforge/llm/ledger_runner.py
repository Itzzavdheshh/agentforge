"""Shared ledgered provider execution, conservative retry, and schema JSON parsing."""

from __future__ import annotations

import json
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings, redact_secrets
from agentforge.jobs.budget import BudgetReservationService
from agentforge.llm.base import (
    LLMRequest,
    LLMResponse,
    PreDispatchLocalError,
    ProviderCallError,
)
from agentforge.security.circuit_breaker import ProviderCircuitBreaker
from agentforge.storage.enums import CallOutcome, FailureCategory

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ExceptionClassification:
    """Conservative billing/retry classification for provider exceptions."""

    outcome: CallOutcome
    category: FailureCategory
    retryable: bool
    retry_after_seconds: float | None
    trip_circuit: bool


@dataclass(frozen=True, slots=True)
class RawProviderReply:
    """Normalized internal reply returned by a provider invocation seam."""

    text: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


InvokerFn = Callable[[LLMRequest, str, type[BaseModel] | None], Awaitable[RawProviderReply]]
AfterResponseHook = Callable[[str, RawProviderReply], Awaitable[None]]
ExceptionClassifierFn = Callable[[BaseException], ExceptionClassification]


def extract_json_text(raw_text: str) -> str:
    """Strip markdown code fences or leading chatter when parsing structured OSS replies."""
    stripped = raw_text.strip()
    fence = _CODE_FENCE_RE.match(stripped)
    if fence:
        return fence.group(1).strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return stripped
    first_brace = stripped.find("{")
    last_brace = stripped.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        return stripped[first_brace : last_brace + 1].strip()
    return stripped


def estimate_cost_usd(
    *,
    prompt_tokens: int,
    completion_tokens: int,
    input_cost_per_million_usd: float,
    output_cost_per_million_usd: float,
) -> float:
    """Estimate USD token cost with 8-decimal precision without asserting authoritative billing."""
    in_cost = (prompt_tokens / 1_000_000.0) * input_cost_per_million_usd
    out_cost = (completion_tokens / 1_000_000.0) * output_cost_per_million_usd
    return round(in_cost + out_cost, 8)


async def run_ledgered_completion[SchemaT: BaseModel](
    session: AsyncSession,
    *,
    provider_name: str,
    default_model: str,
    max_retries: int,
    retry_base_delay_seconds: float,
    input_cost_per_million_usd: float,
    output_cost_per_million_usd: float,
    settings: Settings,
    budget: BudgetReservationService,
    circuit: ProviderCircuitBreaker,
    invoker: InvokerFn,
    classifier: ExceptionClassifierFn,
    sleep_fn: Callable[[float], Awaitable[None]],
    logger: logging.Logger,
    job_id: str,
    task_id: str | None,
    request: LLMRequest,
    response_schema: type[SchemaT] | None,
    after_response_hook: AfterResponseHook | None = None,
) -> LLMResponse[Any]:
    """Execute one provider completion with atomic reservation, retries, and ledger settlement."""
    if not request.prompt.strip():
        raise PreDispatchLocalError("LLMRequest prompt must be non-empty.")

    model_name = request.model or default_model
    schema_name = response_schema.__name__ if response_schema is not None else ""
    request_hash = request.compute_hash(model_name, schema_name)
    est_total = request.estimate_tokens()
    est_prompt = max(1, est_total - max(1, request.max_output_tokens))
    est_cost = estimate_cost_usd(
        prompt_tokens=est_prompt,
        completion_tokens=max(1, request.max_output_tokens),
        input_cost_per_million_usd=input_cost_per_million_usd,
        output_cost_per_million_usd=output_cost_per_million_usd,
    )
    max_attempts = 1 + max(0, max_retries)
    secrets = settings.active_secrets()

    for attempt in range(max_attempts):
        await circuit.check_allowed()
        receipt = await budget.reserve_call(
            session,
            job_id=job_id,
            task_id=task_id,
            provider=provider_name,
            model=model_name,
            request_hash=request_hash,
            estimate_tokens=est_total,
            estimate_cost_usd=est_cost,
        )

        started = time.monotonic()
        try:
            reply = await invoker(request, model_name, response_schema)
            if after_response_hook is not None:
                await after_response_hook(receipt.call_id, reply)
        except Exception as exc:
            safe_msg = redact_secrets(str(exc), secrets)
            classification = classifier(exc)

            if classification.outcome in (
                CallOutcome.TIMEOUT_UNCERTAIN,
                CallOutcome.UNCERTAIN_OUTCOME,
            ):
                await budget.settle_uncertain(
                    session,
                    call_id=receipt.call_id,
                    outcome=classification.outcome,
                    error_category=classification.category.value,
                    error_message=safe_msg,
                )
                if classification.trip_circuit:
                    await circuit.record_failure()
                raise ProviderCallError(
                    f"{provider_name} call {receipt.call_id} ended with uncertain "
                    f"billing/completion: {safe_msg}",
                    outcome=classification.outcome,
                    category=classification.category,
                    retryable=False,
                    call_id=receipt.call_id,
                ) from exc

            await budget.settle_unbilled_release(
                session,
                call_id=receipt.call_id,
                outcome=classification.outcome,
                error_category=classification.category.value,
                error_message=safe_msg,
            )
            if classification.trip_circuit:
                await circuit.record_failure()

            if classification.retryable and attempt + 1 < max_attempts:
                base = retry_base_delay_seconds
                backoff = base * (2**attempt) + random.uniform(0.0, max(0.05, base * 0.5))
                delay = (
                    classification.retry_after_seconds
                    if classification.retry_after_seconds is not None
                    else backoff
                )
                logger.warning(
                    "Retrying verified-unbilled %s failure (%s) in %.2fs (attempt %d/%d)",
                    provider_name,
                    classification.category.value,
                    delay,
                    attempt + 1,
                    max_attempts,
                )
                await sleep_fn(delay)
                continue

            raise ProviderCallError(
                f"{provider_name} call failed ({classification.category.value}): {safe_msg}",
                outcome=classification.outcome,
                category=classification.category,
                retryable=False,
                retry_after_seconds=classification.retry_after_seconds,
                call_id=receipt.call_id,
            ) from exc

        latency_ms = round((time.monotonic() - started) * 1000.0, 2)
        actual_total = reply.total_tokens if reply.total_tokens > 0 else est_total
        actual_cost = estimate_cost_usd(
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
            input_cost_per_million_usd=input_cost_per_million_usd,
            output_cost_per_million_usd=output_cost_per_million_usd,
        )
        if reply.total_tokens <= 0:
            actual_cost = est_cost

        await budget.settle_succeeded(
            session,
            call_id=receipt.call_id,
            actual_tokens=actual_total,
            actual_cost_usd=actual_cost,
        )
        await circuit.record_success()

        parsed_obj: Any = None
        if response_schema is not None:
            json_text = extract_json_text(reply.text)
            try:
                parsed_obj = response_schema.model_validate_json(json_text)
            except ValidationError:
                parsed_obj = response_schema.model_validate(json.loads(json_text))

        return LLMResponse(
            text=reply.text,
            parsed=parsed_obj,
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
            total_tokens=actual_total,
            estimated_cost_usd=actual_cost,
            provider=provider_name,
            model=model_name,
            call_id=receipt.call_id,
            latency_ms=latency_ms,
            is_estimated_cost=True,
        )

    raise RuntimeError("Unreachable retry loop exit")
