"""Structured Capability & Tool Registry exposing bounded tools with schema validation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings
from agentforge.retrieval.ssrf import SafeHttpFetcher
from agentforge.retrieval.store import SourceStore
from agentforge.retrieval.web import WebSearchClient
from agentforge.tools.math_eval import evaluate_math_expression

RiskLevel = Literal["low", "medium", "high"]

_FORBIDDEN_CAPABILITY_NAMES = frozenset(
    {
        "bash",
        "shell",
        "sh",
        "powershell",
        "cmd",
        "exec_python",
        "eval_python",
        "python_exec",
        "subprocess",
        "run_command",
        "write_file",
    }
)


class CapabilityError(RuntimeError):
    """Base error for capability registry lookup, validation, or policy errors."""


class UnknownCapabilityError(CapabilityError):
    """Raised when an unknown or forbidden capability name is requested."""


class CapabilityInputError(CapabilityError, ValueError):
    """Raised when capability invocation arguments fail Pydantic schema validation."""


class CapabilityDisabledError(CapabilityError):
    """Raised when invoking a capability that is disabled in the current runtime."""


class MathEvalInput(BaseModel):
    """Schema-validated arguments for deterministic primitive AST math evaluation."""

    model_config = ConfigDict(extra="forbid")

    expression: str = Field(..., min_length=1, max_length=512)
    variables: dict[str, int | float] | None = None


class FetchUrlInput(BaseModel):
    """Schema-validated arguments for SSRF-guarded URL fetching into job SourceStore."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(..., min_length=8, max_length=2048)


class ReadStoredSourceInput(BaseModel):
    """Schema-validated arguments for job-scoped untrusted-framed SourceStore retrieval."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(..., min_length=4, max_length=64)


class WebSearchInput(BaseModel):
    """Schema-validated arguments for web search capability."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=2, max_length=300)
    max_results: int = Field(default=5, ge=1, le=10)


@dataclass(frozen=True, slots=True)
class CapabilityContext:
    """Execution scope binding a tool call cleanly to its owning job & DB session."""

    job_id: str | None = None
    session: AsyncSession | None = None


CapabilityHandler = Callable[
    [BaseModel, CapabilityContext],
    Awaitable[dict[str, Any]],
]


@dataclass(frozen=True, slots=True)
class CapabilityDescriptor:
    """Metadata and schema definition for a registered AgentForge capability."""

    name: str
    description: str
    risk_level: RiskLevel
    requires_secret: str | None
    enabled: bool
    input_model: type[BaseModel]
    handler: CapabilityHandler

    def to_schema_dict(self) -> dict[str, Any]:
        """Export portable JSON Schema descriptor safe for planning/tool specs."""
        return {
            "name": self.name,
            "description": self.description,
            "risk_level": self.risk_level,
            "requires_secret": self.requires_secret,
            "enabled": self.enabled,
            "input_schema": self.input_model.model_json_schema(),
        }


@dataclass(frozen=True, slots=True)
class CapabilityExecutionResult:
    """Structured result from invoking a registered capability."""

    tool_name: str
    ok: bool
    output: dict[str, Any]
    error: str | None = None


class CapabilityRegistry:
    """Central registry controlling which bounded tools specialists may discover or invoke."""

    def __init__(self) -> None:
        self._descriptors: dict[str, CapabilityDescriptor] = {}

    def register(self, descriptor: CapabilityDescriptor) -> None:
        """Register a safe capability descriptor, rejecting forbidden execution tool names."""
        normalized = descriptor.name.strip().lower()
        if not normalized or normalized in _FORBIDDEN_CAPABILITY_NAMES:
            raise CapabilityError(
                f"Capability name '{descriptor.name}' is forbidden under AgentForge policy."
            )
        if descriptor.name in self._descriptors:
            raise CapabilityError(f"Duplicate capability registration: '{descriptor.name}'")
        self._descriptors[descriptor.name] = descriptor

    def get(self, name: str) -> CapabilityDescriptor | None:
        return self._descriptors.get(name)

    def list_descriptors(
        self, *, include_disabled: bool = True
    ) -> tuple[CapabilityDescriptor, ...]:
        items = list(self._descriptors.values())
        if not include_disabled:
            items = [item for item in items if item.enabled]
        return tuple(items)

    def export_json_schemas(self, *, only_enabled: bool = True) -> list[dict[str, Any]]:
        return [
            desc.to_schema_dict()
            for desc in self.list_descriptors(include_disabled=not only_enabled)
        ]

    async def invoke(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        context: CapabilityContext | None = None,
    ) -> CapabilityExecutionResult:
        """Validate schema & enablement then invoke a registered capability safely."""
        desc = self._descriptors.get(name)
        if desc is None:
            raise UnknownCapabilityError(f"Unknown capability: '{name}'")
        if not desc.enabled:
            raise CapabilityDisabledError(
                f"Capability '{name}' is disabled in current configuration "
                f"(requires={desc.requires_secret or 'operator enablement'})."
            )

        try:
            validated_model = desc.input_model.model_validate(dict(arguments))
        except ValidationError as exc:
            raise CapabilityInputError(f"Invalid arguments for '{name}': {exc}") from exc

        ctx = context or CapabilityContext()
        payload = await desc.handler(validated_model, ctx)
        return CapabilityExecutionResult(tool_name=name, ok=True, output=payload)


def create_default_registry(
    settings: Settings | None = None,
    *,
    fetcher: SafeHttpFetcher | None = None,
    source_store: SourceStore | None = None,
    search_client: WebSearchClient | None = None,
) -> CapabilityRegistry:
    """Build the default Milestone 3 safe capability registry."""
    cfg = settings or Settings()
    active_fetcher = fetcher or SafeHttpFetcher(cfg)
    active_store = source_store or SourceStore(cfg)
    active_search = search_client or WebSearchClient(cfg)

    registry = CapabilityRegistry()

    async def _handle_math(args: BaseModel, _ctx: CapabilityContext) -> dict[str, Any]:
        assert isinstance(args, MathEvalInput)
        res = evaluate_math_expression(
            args.expression, variables=args.variables, settings=cfg
        )
        return {
            "expression": res.expression,
            "value": res.value,
            "formatted_value": res.formatted_value,
            "elapsed_ms": res.elapsed_ms,
            "node_count": res.node_count,
        }

    async def _handle_fetch_url(args: BaseModel, ctx: CapabilityContext) -> dict[str, Any]:
        assert isinstance(args, FetchUrlInput)
        if ctx.session is None or not ctx.job_id:
            raise CapabilityInputError("fetch_url requires an active job_id and DB session.")
        record = await active_store.fetch_and_store_url(
            ctx.session,
            job_id=ctx.job_id,
            url=args.url,
            fetcher=active_fetcher,
        )
        return {
            "source_id": record.id,
            "job_id": record.job_id,
            "url": record.url,
            "title": record.title,
            "content_hash": record.content_hash,
            "char_count": len(record.cleaned_text),
            "retrieved_at": record.retrieved_at.isoformat(),
        }

    async def _handle_read_source(args: BaseModel, ctx: CapabilityContext) -> dict[str, Any]:
        assert isinstance(args, ReadStoredSourceInput)
        if ctx.session is None or not ctx.job_id:
            raise CapabilityInputError(
                "read_stored_source requires an active job_id and DB session."
            )
        framed = await active_store.read_framed_source(
            ctx.session, job_id=ctx.job_id, source_id=args.source_id
        )
        if framed is None:
            return {"found": False, "source_id": args.source_id, "framed_content": None}
        return {"found": True, "source_id": args.source_id, "framed_content": framed}

    async def _handle_web_search(args: BaseModel, _ctx: CapabilityContext) -> dict[str, Any]:
        assert isinstance(args, WebSearchInput)
        resp = await active_search.search(args.query, max_results=args.max_results)
        return {
            "query": resp.query,
            "available": resp.available,
            "provider": resp.provider,
            "detail": resp.detail,
            "hits": [
                {
                    "title": hit.title,
                    "url": hit.url,
                    "snippet": hit.snippet,
                    "score": hit.score,
                    "provider": hit.provider,
                }
                for hit in resp.hits
            ],
        }

    registry.register(
        CapabilityDescriptor(
            name="evaluate_math",
            description=(
                "Deterministically evaluate primitive arithmetic/math formulas via safe AST."
            ),
            risk_level="low",
            requires_secret=None,
            enabled=True,
            input_model=MathEvalInput,
            handler=_handle_math,
        )
    )
    registry.register(
        CapabilityDescriptor(
            name="fetch_url",
            description=(
                "Fetch a public HTTP/HTTPS document with SSRF guards and store hashed text."
            ),
            risk_level="medium",
            requires_secret=None,
            enabled=True,
            input_model=FetchUrlInput,
            handler=_handle_fetch_url,
        )
    )
    registry.register(
        CapabilityDescriptor(
            name="read_stored_source",
            description=(
                "Read a job-owned SourceStore record wrapped in untrusted evidence markers."
            ),
            risk_level="low",
            requires_secret=None,
            enabled=True,
            input_model=ReadStoredSourceInput,
            handler=_handle_read_source,
        )
    )
    has_tavily = bool(cfg.tavily_api_key and cfg.tavily_api_key.get_secret_value().strip())
    registry.register(
        CapabilityDescriptor(
            name="web_search",
            description="Search the web via Tavily API with SSRF filtering on returned URLs.",
            risk_level="medium",
            requires_secret="AGENTFORGE_TAVILY_API_KEY",
            enabled=has_tavily,
            input_model=WebSearchInput,
            handler=_handle_web_search,
        )
    )

    return registry
