"""Google Gemini provider via Google AI Studio (`google-genai`) with conservative ledgering."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx
import httpx2
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings
from agentforge.jobs.budget import BudgetReservationService
from agentforge.llm.base import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    PreDispatchLocalError,
    ProviderHealth,
)
from agentforge.llm.ledger_runner import (
    AfterResponseHook as AfterResponseHook,
)
from agentforge.llm.ledger_runner import (
    ExceptionClassification as ExceptionClassification,
)
from agentforge.llm.ledger_runner import (
    InvokerFn as InvokerFn,
)
from agentforge.llm.ledger_runner import (
    RawProviderReply as RawProviderReply,
)
from agentforge.llm.ledger_runner import (
    estimate_cost_usd,
    run_ledgered_completion,
)
from agentforge.security.circuit_breaker import ProviderCircuitBreaker
from agentforge.storage.enums import CallOutcome, FailureCategory

logger = logging.getLogger(__name__)
ModelT = TypeVar("ModelT", bound=BaseModel)


def _extract_retry_after(exc: genai_errors.APIError) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        parsed = float(raw)
        return parsed if 0.0 <= parsed <= 120.0 else None
    except ValueError:
        return None


def classify_gemini_exception(exc: BaseException) -> ExceptionClassification:
    """Classify Gemini/transport exceptions conservatively without assuming ambiguous 4xx unbilled.

    Verified unbilled Gemini API error responses (Google Gemini API billing docs: only 200 OK
    generations are billed; explicit API error payloads 400/401/402/403/404/429/500/503 are not):
    - 429 (`RESOURCE_EXHAUSTED`): unbilled, retryable honoring Retry-After.
    - 500/503 (`INTERNAL`/`UNAVAILABLE`): unbilled server error, bounded retryable.
    - 400/404: unbilled non-transient client error, NOT retryable.
    - 401/402/403: unbilled auth/billing/permission error, NOT retryable.
    - Any other status (408/502/504/unparsed proxy code), read timeout, mid-flight socket reset,
      or post-dispatch ambiguity: conservatively classified UNCERTAIN_OUTCOME, NEVER retried.
    """
    if isinstance(exc, PreDispatchLocalError | ValidationError):
        return ExceptionClassification(
            outcome=CallOutcome.PRE_DISPATCH_FAILURE,
            category=FailureCategory.PRE_DISPATCH_VALIDATION,
            retryable=False,
            retry_after_seconds=None,
            trip_circuit=False,
        )

    if isinstance(
        exc,
        httpx.ConnectError | httpx2.ConnectError | socket.gaierror | ConnectionRefusedError,
    ):
        return ExceptionClassification(
            outcome=CallOutcome.PRE_DISPATCH_FAILURE,
            category=FailureCategory.PRE_DISPATCH_CONNECT,
            retryable=True,
            retry_after_seconds=None,
            trip_circuit=True,
        )

    if isinstance(
        exc,
        TimeoutError | asyncio.TimeoutError | httpx.TimeoutException | httpx2.TimeoutException,
    ):
        return ExceptionClassification(
            outcome=CallOutcome.TIMEOUT_UNCERTAIN,
            category=FailureCategory.TIMEOUT_UNCERTAIN,
            retryable=False,
            retry_after_seconds=None,
            trip_circuit=True,
        )

    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if code == 429:
            return ExceptionClassification(
                outcome=CallOutcome.RATE_LIMITED,
                category=FailureCategory.RATE_LIMIT,
                retryable=True,
                retry_after_seconds=_extract_retry_after(exc),
                trip_circuit=True,
            )
        if code in (500, 503):
            return ExceptionClassification(
                outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE,
                category=FailureCategory.PROVIDER_UNAVAILABLE,
                retryable=True,
                retry_after_seconds=None,
                trip_circuit=True,
            )
        if code in (400, 404):
            return ExceptionClassification(
                outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE,
                category=FailureCategory.CLIENT_INVALID,
                retryable=False,
                retry_after_seconds=None,
                trip_circuit=False,
            )
        if code in (401, 402, 403):
            return ExceptionClassification(
                outcome=CallOutcome.CONFIRMED_PROVIDER_FAILURE,
                category=FailureCategory.AUTH_OR_PERMISSION,
                retryable=False,
                retry_after_seconds=None,
                trip_circuit=True,
            )
        # Ambiguous HTTP status (e.g. 408, 502, 504, gateway error): billing status unknown.
        return ExceptionClassification(
            outcome=CallOutcome.UNCERTAIN_OUTCOME,
            category=FailureCategory.AMBIGUOUS_PROVIDER_ERROR,
            retryable=False,
            retry_after_seconds=None,
            trip_circuit=True,
        )

    # Mid-flight socket drop, stream truncation, or unexpected post-dispatch error.
    return ExceptionClassification(
        outcome=CallOutcome.UNCERTAIN_OUTCOME,
        category=FailureCategory.AMBIGUOUS_PROVIDER_ERROR,
        retryable=False,
        retry_after_seconds=None,
        trip_circuit=True,
    )


def _to_gemini_compatible_schema(schema_cls: type[BaseModel]) -> dict[str, Any]:
    """Generate JSON Schema stripped of `additionalProperties` for Gemini Developer API."""
    raw = schema_cls.model_json_schema()

    def _clean(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: _clean(v)
                for k, v in obj.items()
                if k not in ("additionalProperties", "additional_properties")
            }
        if isinstance(obj, list):
            return [_clean(item) for item in obj]
        return obj

    cleaned = _clean(raw)
    assert isinstance(cleaned, dict)
    return cleaned


class GeminiProvider(LLMProvider):
    """Google AI Studio Gemini implementation with atomic reservations and single-attempt SDK."""

    provider_name = "gemini"

    def __init__(
        self,
        settings: Settings,
        *,
        budget_service: BudgetReservationService | None = None,
        circuit_breaker: ProviderCircuitBreaker | None = None,
        invoker: InvokerFn | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        after_response_hook: AfterResponseHook | None = None,
    ) -> None:
        self._settings = settings
        self._budget = budget_service or BudgetReservationService(settings)
        self._circuit = circuit_breaker or ProviderCircuitBreaker(
            failure_threshold=settings.provider_circuit_breaker_failures,
            cooldown_seconds=settings.provider_circuit_breaker_cooldown_seconds,
        )
        self._invoker = invoker
        self._sleep = sleep_fn or asyncio.sleep
        self._after_response_hook = after_response_hook
        self._client: genai.Client | None = None

    def _estimate_cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        return estimate_cost_usd(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            input_cost_per_million_usd=self._settings.gemini_input_cost_per_million_usd,
            output_cost_per_million_usd=self._settings.gemini_output_cost_per_million_usd,
        )

    def _estimate_worst_case_cost(self, request: LLMRequest) -> tuple[int, float]:
        est_total = request.estimate_tokens()
        est_prompt = max(1, est_total - max(1, request.max_output_tokens))
        return est_total, self._estimate_cost_usd(est_prompt, max(1, request.max_output_tokens))

    def _get_client(self) -> genai.Client:
        if self._client is not None:
            return self._client
        key = self._settings.gemini_api_key
        if key is None or not key.get_secret_value().strip():
            raise PreDispatchLocalError(
                "AGENTFORGE_GEMINI_API_KEY is not configured in local environment/.env."
            )
        timeout_ms = max(1000, int(self._settings.gemini_timeout_seconds * 1000))
        # Explicitly set attempts=1 so google-genai never hides retries behind our usage ledger.
        http_opts = genai_types.HttpOptions(
            timeout=timeout_ms,
            retry_options=genai_types.HttpRetryOptions(attempts=1),
        )
        self._client = genai.Client(
            api_key=key.get_secret_value(),
            http_options=http_opts,
        )
        return self._client

    async def _default_invoke(
        self,
        request: LLMRequest,
        model_name: str,
        response_schema: type[BaseModel] | None,
    ) -> RawProviderReply:
        client = self._get_client()
        config_kwargs: dict[str, Any] = {
            "temperature": request.temperature,
            "max_output_tokens": request.max_output_tokens,
        }
        if request.system_instruction:
            config_kwargs["system_instruction"] = request.system_instruction
        if response_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_schema"] = _to_gemini_compatible_schema(response_schema)

        gen_config = genai_types.GenerateContentConfig(**config_kwargs)
        resp = await client.aio.models.generate_content(
            model=model_name,
            contents=request.prompt,
            config=gen_config,
        )
        usage = resp.usage_metadata
        prompt_tok = int(getattr(usage, "prompt_token_count", None) or 0)
        cand_tok = int(getattr(usage, "candidates_token_count", None) or 0)
        total_tok = int(getattr(usage, "total_token_count", None) or (prompt_tok + cand_tok))
        text = resp.text or ""
        return RawProviderReply(
            text=text,
            prompt_tokens=prompt_tok,
            completion_tokens=cand_tok,
            total_tokens=total_tok,
        )

    async def complete_text(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        request: LLMRequest,
    ) -> LLMResponse[BaseModel]:
        return await self._execute_with_ledger(
            session,
            job_id=job_id,
            task_id=task_id,
            request=request,
            response_schema=None,
        )

    async def complete_structured(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        request: LLMRequest,
        response_schema: type[ModelT],
    ) -> LLMResponse[ModelT]:
        return await self._execute_with_ledger(
            session,
            job_id=job_id,
            task_id=task_id,
            request=request,
            response_schema=response_schema,
        )

    async def _execute_with_ledger(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        request: LLMRequest,
        response_schema: type[ModelT] | None,
    ) -> LLMResponse[Any]:
        return await run_ledgered_completion(
            session,
            provider_name=self.provider_name,
            default_model=self._settings.gemini_model,
            max_retries=self._settings.gemini_max_retries,
            retry_base_delay_seconds=self._settings.gemini_retry_base_delay_seconds,
            input_cost_per_million_usd=self._settings.gemini_input_cost_per_million_usd,
            output_cost_per_million_usd=self._settings.gemini_output_cost_per_million_usd,
            settings=self._settings,
            budget=self._budget,
            circuit=self._circuit,
            invoker=self._invoker or self._default_invoke,
            classifier=classify_gemini_exception,
            sleep_fn=self._sleep,
            logger=logger,
            job_id=job_id,
            task_id=task_id,
            request=request,
            response_schema=response_schema,
            after_response_hook=self._after_response_hook,
        )

    async def health_check(self) -> ProviderHealth:
        if self._circuit.is_open:
            return ProviderHealth(
                healthy=False,
                provider=self.provider_name,
                model=self._settings.gemini_model,
                detail="Circuit breaker is OPEN",
            )
        if (
            self._settings.gemini_api_key is None
            or not self._settings.gemini_api_key.get_secret_value()
        ):
            return ProviderHealth(
                healthy=False,
                provider=self.provider_name,
                model=self._settings.gemini_model,
                detail="API key not configured",
            )
        return ProviderHealth(
            healthy=True,
            provider=self.provider_name,
            model=self._settings.gemini_model,
            detail="Configured and circuit CLOSED",
        )

    def circuit_status(self) -> dict[str, Any]:
        """Return non-sensitive circuit breaker snapshot for Gemini calls."""
        return self._circuit.status_snapshot()
