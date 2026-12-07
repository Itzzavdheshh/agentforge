"""OpenAI-compatible small/open-weight LLM provider (Ollama, vLLM, llama.cpp, Groq)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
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
    AfterResponseHook,
    ExceptionClassification,
    InvokerFn,
    RawProviderReply,
    run_ledgered_completion,
)
from agentforge.security.circuit_breaker import ProviderCircuitBreaker
from agentforge.storage.enums import CallOutcome, FailureCategory

logger = logging.getLogger(__name__)
ModelT = TypeVar("ModelT", bound=BaseModel)


def _extract_http_retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        parsed = float(raw)
        return parsed if 0.0 <= parsed <= 120.0 else None
    except ValueError:
        return None


def classify_openai_http_exception(exc: BaseException) -> ExceptionClassification:
    """Classify OpenAI-compatible HTTP/transport errors with the same conservative rules."""
    if isinstance(exc, PreDispatchLocalError | ValidationError):
        return ExceptionClassification(
            outcome=CallOutcome.PRE_DISPATCH_FAILURE,
            category=FailureCategory.PRE_DISPATCH_VALIDATION,
            retryable=False,
            retry_after_seconds=None,
            trip_circuit=False,
        )

    if isinstance(exc, httpx.ConnectError | socket.gaierror | ConnectionRefusedError):
        return ExceptionClassification(
            outcome=CallOutcome.PRE_DISPATCH_FAILURE,
            category=FailureCategory.PRE_DISPATCH_CONNECT,
            retryable=True,
            retry_after_seconds=None,
            trip_circuit=True,
        )

    if isinstance(exc, TimeoutError | asyncio.TimeoutError | httpx.TimeoutException):
        return ExceptionClassification(
            outcome=CallOutcome.TIMEOUT_UNCERTAIN,
            category=FailureCategory.TIMEOUT_UNCERTAIN,
            retryable=False,
            retry_after_seconds=None,
            trip_circuit=True,
        )

    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return ExceptionClassification(
                outcome=CallOutcome.RATE_LIMITED,
                category=FailureCategory.RATE_LIMIT,
                retryable=True,
                retry_after_seconds=_extract_http_retry_after(exc.response),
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
        if code in (400, 404, 422):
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
        return ExceptionClassification(
            outcome=CallOutcome.UNCERTAIN_OUTCOME,
            category=FailureCategory.AMBIGUOUS_PROVIDER_ERROR,
            retryable=False,
            retry_after_seconds=None,
            trip_circuit=True,
        )

    return ExceptionClassification(
        outcome=CallOutcome.UNCERTAIN_OUTCOME,
        category=FailureCategory.AMBIGUOUS_PROVIDER_ERROR,
        retryable=False,
        retry_after_seconds=None,
        trip_circuit=True,
    )


def _validate_base_url(raw_url: str | None) -> str:
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        raise PreDispatchLocalError(
            "AGENTFORGE_OSS_BASE_URL is not configured for OpenAICompatibleProvider."
        )
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise PreDispatchLocalError("AGENTFORGE_OSS_BASE_URL must be a valid http/https base URL.")
    return cleaned


class OpenAICompatibleProvider(LLMProvider):
    """Pluggable small/open-weight adapter targeting OpenAI `/chat/completions` endpoints."""

    provider_name = "openai_compatible"

    def __init__(
        self,
        settings: Settings,
        *,
        budget_service: BudgetReservationService | None = None,
        circuit_breaker: ProviderCircuitBreaker | None = None,
        invoker: InvokerFn | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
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
        self._transport = transport
        self._sleep = sleep_fn or asyncio.sleep
        self._after_response_hook = after_response_hook

    async def _default_invoke(
        self,
        request: LLMRequest,
        model_name: str,
        response_schema: type[BaseModel] | None,
    ) -> RawProviderReply:
        base_url = _validate_base_url(self._settings.oss_base_url)
        endpoint = (
            base_url
            if base_url.endswith("/chat/completions")
            else f"{base_url}/chat/completions"
        )

        messages: list[dict[str, str]] = []
        sys_parts: list[str] = []
        if request.system_instruction:
            sys_parts.append(request.system_instruction.strip())

        payload: dict[str, Any] = {
            "model": model_name,
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
            "stream": False,
        }

        if response_schema is not None:
            schema_dict = response_schema.model_json_schema()
            sys_parts.append(
                "Return ONLY valid JSON matching this schema without extra keys or prose: "
                + json.dumps(schema_dict, ensure_ascii=True)
            )
            if self._settings.oss_use_json_schema:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": response_schema.__name__,
                        "strict": True,
                        "schema": schema_dict,
                    },
                }
            else:
                payload["response_format"] = {"type": "json_object"}

        if sys_parts:
            messages.append({"role": "system", "content": "\n\n".join(sys_parts)})
        messages.append({"role": "user", "content": request.prompt})
        payload["messages"] = messages

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._settings.oss_api_key and self._settings.oss_api_key.get_secret_value().strip():
            headers["Authorization"] = f"Bearer {self._settings.oss_api_key.get_secret_value()}"

        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self._settings.oss_timeout_seconds,
            trust_env=False,
        ) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()

        choices = data.get("choices") or []
        if not choices or not isinstance(choices, list):
            raise RuntimeError("OpenAI-compatible response contained empty choices array.")
        message = choices[0].get("message") or {}
        text = str(message.get("content") or "")

        usage = data.get("usage") or {}
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        cand_tok = int(usage.get("completion_tokens") or 0)
        total_tok = int(usage.get("total_tokens") or (prompt_tok + cand_tok))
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
        return await run_ledgered_completion(
            session,
            provider_name=self.provider_name,
            default_model=self._settings.oss_model,
            max_retries=self._settings.oss_max_retries,
            retry_base_delay_seconds=self._settings.gemini_retry_base_delay_seconds,
            input_cost_per_million_usd=self._settings.oss_input_cost_per_million_usd,
            output_cost_per_million_usd=self._settings.oss_output_cost_per_million_usd,
            settings=self._settings,
            budget=self._budget,
            circuit=self._circuit,
            invoker=self._invoker or self._default_invoke,
            classifier=classify_openai_http_exception,
            sleep_fn=self._sleep,
            logger=logger,
            job_id=job_id,
            task_id=task_id,
            request=request,
            response_schema=None,
            after_response_hook=self._after_response_hook,
        )

    async def complete_structured[SchemaT: BaseModel](
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        request: LLMRequest,
        response_schema: type[SchemaT],
    ) -> LLMResponse[SchemaT]:
        return await run_ledgered_completion(
            session,
            provider_name=self.provider_name,
            default_model=self._settings.oss_model,
            max_retries=self._settings.oss_max_retries,
            retry_base_delay_seconds=self._settings.gemini_retry_base_delay_seconds,
            input_cost_per_million_usd=self._settings.oss_input_cost_per_million_usd,
            output_cost_per_million_usd=self._settings.oss_output_cost_per_million_usd,
            settings=self._settings,
            budget=self._budget,
            circuit=self._circuit,
            invoker=self._invoker or self._default_invoke,
            classifier=classify_openai_http_exception,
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
                model=self._settings.oss_model,
                detail="Circuit breaker is OPEN",
            )
        try:
            _validate_base_url(self._settings.oss_base_url)
        except PreDispatchLocalError as exc:
            return ProviderHealth(
                healthy=False,
                provider=self.provider_name,
                model=self._settings.oss_model,
                detail=str(exc),
            )
        return ProviderHealth(
            healthy=True,
            provider=self.provider_name,
            model=self._settings.oss_model,
            detail="OpenAI-compatible endpoint configured and circuit CLOSED",
        )

    def circuit_status(self) -> dict[str, Any]:
        """Return non-sensitive circuit breaker snapshot for OpenAI-compatible calls."""
        return self._circuit.status_snapshot()
