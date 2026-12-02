"""Dynamic specialist runner with strict per-specialist tool allowlist enforcement."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings, redact_secrets
from agentforge.llm.base import LLMProvider, LLMRequest
from agentforge.orchestration.schemas import (
    ExtractedClaimDraft,
    SpecialistOutput,
    SpecialistSpec,
    SpecialistTurnDecision,
    ToolInvocationRecord,
    make_task_node_db_id,
)
from agentforge.retrieval.ssrf import FetchError, SSRFBlockedError
from agentforge.tools.math_eval import MathEvaluationError
from agentforge.tools.registry import (
    CapabilityContext,
    CapabilityError,
    CapabilityExecutionResult,
    CapabilityRegistry,
)


class UnauthorizedToolError(PermissionError):
    """Raised when a specialist attempts to invoke a tool outside its SpecialistSpec."""


class SpecialistCancelledError(RuntimeError):
    """Raised when a running specialist observes cooperative cancellation."""


async def invoke_specialist_tool(
    specialist: SpecialistSpec,
    registry: CapabilityRegistry,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    context: CapabilityContext,
) -> CapabilityExecutionResult:
    """Strictly enforce `specialist.allowed_tools` before delegating to CapabilityRegistry."""
    if tool_name not in specialist.allowed_tools:
        raise UnauthorizedToolError(
            f"Specialist '{specialist.role_title}' attempted unauthorized tool '{tool_name}'. "
            f"Allowed tools: {specialist.allowed_tools}."
        )
    return await registry.invoke(tool_name, arguments, context=context)


def _summarize_upstream(upstream_outputs: Mapping[str, SpecialistOutput]) -> str:
    if not upstream_outputs:
        return "None (root parallel branch)."
    parts: list[str] = []
    for nid, out in upstream_outputs.items():
        parts.append(
            f"--- Upstream Node '{nid}' ({out.role_title}) ---\n"
            f"Summary: {out.summary}\n"
            f"Source IDs: {', '.join(out.source_ids) if out.source_ids else 'none'}\n"
            f"Claims: {len(out.claims)}"
        )
    return "\n\n".join(parts)


class SpecialistRunner:
    """Executes an isolated SpecialistSpec step loop under bounded tools and step caps."""

    def __init__(
        self,
        *,
        settings: Settings,
        llm: LLMProvider,
        registry: CapabilityRegistry,
    ) -> None:
        self._settings = settings
        self._llm = llm
        self._registry = registry

    def _allowed_tool_schemas(self, spec: SpecialistSpec) -> list[dict[str, Any]]:
        allowed = set(spec.allowed_tools)
        max_steps = 4
        _ = max_steps
        return [
            desc.to_schema_dict()
            for desc in self._registry.list_descriptors(include_disabled=False)
            if desc.name in allowed
        ]

    async def execute_node(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        node_id: str,
        spec: SpecialistSpec,
        prompt: str,
        upstream_outputs: Mapping[str, SpecialistOutput],
        cancel_event: asyncio.Event | None = None,
    ) -> SpecialistOutput:
        """Run one dynamic specialist until FINISH or max_steps within isolated context."""
        db_node_id = make_task_node_db_id(job_id, node_id)
        allowed_schemas = self._allowed_tool_schemas(spec)
        upstream_block = _summarize_upstream(upstream_outputs)
        secrets = self._settings.active_secrets()

        traces: list[ToolInvocationRecord] = []
        observations: list[str] = []
        collected_sources: list[str] = []
        latest_claims: list[ExtractedClaimDraft] = []
        latest_gaps: list[str] = []
        latest_summary = ""
        tokens_used = 0

        for step in range(1, spec.max_steps + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise SpecialistCancelledError(
                    f"Specialist '{node_id}' cancelled before step {step}."
                )

            obs_text = "\n".join(observations) if observations else "No prior tool calls yet."
            tools_desc = json.dumps(allowed_schemas, indent=2) if allowed_schemas else "[]"
            step_req = LLMRequest(
                prompt=(
                    f"Job Prompt:\n{prompt.strip()}\n\n"
                    f"Your Assigned Objective (node_id='{node_id}'):\n{spec.objective}\n\n"
                    f"Upstream Dependency Outputs:\n{upstream_block}\n\n"
                    f"Permitted Tools ONLY:\n{tools_desc}\n\n"
                    f"Prior Tool Observations:\n{obs_text}\n\n"
                    f"Step {step} of {spec.max_steps}. Choose action='CALL_TOOL' (with exact "
                    f"permitted tool_name & valid JSON string tool_arguments_json) OR "
                    f"action='FINISH' with summary and structured claims."
                ),
                system_instruction=spec.system_prompt,
                max_output_tokens=1024,
                temperature=0.0,
            )
            resp = await self._llm.complete_structured(
                session,
                job_id=job_id,
                task_id=db_node_id,
                request=step_req,
                response_schema=SpecialistTurnDecision,
            )
            tokens_used += resp.total_tokens
            assert resp.parsed is not None
            decision = resp.parsed

            if decision.claims:
                latest_claims = decision.claims
            if decision.evidence_gaps:
                latest_gaps = decision.evidence_gaps
            if decision.summary:
                latest_summary = decision.summary

            if decision.action == "FINISH":
                summary = decision.summary.strip() or latest_summary or spec.objective
                for claim in latest_claims:
                    for sid in claim.source_ids:
                        if sid and sid not in collected_sources:
                            collected_sources.append(sid)
                return SpecialistOutput(
                    node_id=node_id,
                    role_title=spec.role_title,
                    summary=summary,
                    claims=latest_claims,
                    source_ids=collected_sources,
                    evidence_gaps=latest_gaps,
                    tool_traces=traces,
                    steps_used=step,
                    tokens_used=tokens_used,
                )

            tool_name = (decision.tool_name or "").strip()
            raw_args = decision.tool_arguments_json or "{}"
            try:
                parsed_obj = json.loads(raw_args)
                if not isinstance(parsed_obj, dict):
                    raise ValueError("tool_arguments_json must decode to a JSON object.")
                parsed_args: dict[str, Any] = parsed_obj
            except (json.JSONDecodeError, ValueError) as exc:
                safe_err = redact_secrets(str(exc), secrets)
                traces.append(
                    ToolInvocationRecord(
                        step=step,
                        tool_name=tool_name or "<invalid_json>",
                        arguments={},
                        ok=False,
                        output_preview=f"Invalid JSON tool arguments: {safe_err}"[:300],
                    )
                )
                observations.append(f"Step {step} tool arg parse error: {safe_err}")
                continue

            try:
                tool_res = await invoke_specialist_tool(
                    spec,
                    self._registry,
                    tool_name,
                    parsed_args,
                    context=CapabilityContext(job_id=job_id, session=session),
                )
            except UnauthorizedToolError:
                raise
            except (CapabilityError, SSRFBlockedError, FetchError, MathEvaluationError) as exc:
                safe_err = redact_secrets(str(exc), secrets)
                traces.append(
                    ToolInvocationRecord(
                        step=step,
                        tool_name=tool_name,
                        arguments=parsed_args,
                        ok=False,
                        output_preview=safe_err[:300],
                    )
                )
                observations.append(f"Step {step} tool '{tool_name}' failed: {safe_err}")
                continue

            if "source_id" in tool_res.output:
                sid = str(tool_res.output["source_id"])
                if sid and sid not in collected_sources:
                    collected_sources.append(sid)

            preview_json = json.dumps(tool_res.output, ensure_ascii=True)[:1200]
            traces.append(
                ToolInvocationRecord(
                    step=step,
                    tool_name=tool_name,
                    arguments=parsed_args,
                    ok=True,
                    output_preview=preview_json[:300],
                )
            )
            observations.append(f"Step {step} tool '{tool_name}' output:\n{preview_json}")

        if cancel_event is not None and cancel_event.is_set():
            raise SpecialistCancelledError(f"Specialist '{node_id}' cancelled after step loop.")

        if not latest_summary:
            latest_summary = (
                f"Completed bounded execution for {spec.role_title} ({len(traces)} tool steps)."
            )
        if "Reached max_steps limit before explicit FINISH." not in latest_gaps:
            latest_gaps = [*latest_gaps, "Reached max_steps limit before explicit FINISH."]
        return SpecialistOutput(
            node_id=node_id,
            role_title=spec.role_title,
            summary=latest_summary,
            claims=latest_claims,
            source_ids=collected_sources,
            evidence_gaps=latest_gaps,
            tool_traces=traces,
            steps_used=spec.max_steps,
            tokens_used=tokens_used,
        )
