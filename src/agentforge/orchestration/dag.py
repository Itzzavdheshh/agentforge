"""Bounded concurrent TaskDAG orchestrator with checkpointing, cancellation, and replanning."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import Settings, redact_secrets
from agentforge.jobs.budget import BudgetExceededError, EmergencyStopError
from agentforge.llm.base import LLMProvider
from agentforge.orchestration.checkpoints import sanitize_json_payload
from agentforge.orchestration.lead import LeadPlanner
from agentforge.orchestration.schemas import (
    NodeTimingRecord,
    SpecialistOutput,
    TaskDAGPlan,
    TaskNodeSpec,
    make_task_node_db_id,
    validate_dag_plan,
)
from agentforge.orchestration.specialist import (
    SpecialistCancelledError,
    SpecialistRunner,
    UnauthorizedToolError,
)
from agentforge.storage.db import begin_write_transaction
from agentforge.storage.enums import TaskNodeStatus
from agentforge.storage.models import JobEvent, TaskNode, utc_now
from agentforge.tools.registry import CapabilityRegistry


class DAGExecutionResult(BaseModel):
    """Auditable outcome of executing a TaskDAGPlan."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: Literal["COMPLETED", "PARTIAL", "FAILED", "CANCELLED"]
    completed_outputs: dict[str, SpecialistOutput] = Field(default_factory=dict)
    recovered_failures: dict[str, str] = Field(default_factory=dict)
    failed_nodes: dict[str, str] = Field(default_factory=dict)
    cancelled_nodes: list[str] = Field(default_factory=list)
    timings: dict[str, NodeTimingRecord] = Field(default_factory=dict)
    replans_used: int = 0
    total_tokens_used: int = 0


class TaskDAGOrchestrator:
    """Executes TaskDAGPlans with bounded concurrency, isolated DB sessions, and replans."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        llm: LLMProvider,
        registry: CapabilityRegistry,
        lead_planner: LeadPlanner | None = None,
        specialist_runner: SpecialistRunner | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._llm = llm
        self._registry = registry
        self._lead = lead_planner or LeadPlanner(settings=settings, llm=llm, registry=registry)
        self._runner = specialist_runner or SpecialistRunner(
            settings=settings, llm=llm, registry=registry
        )

    async def _persist_initial_nodes(
        self,
        *,
        job_id: str,
        plan: TaskDAGPlan,
        existing_node_ids: set[str] | None = None,
    ) -> None:
        now = utc_now()
        skip_ids = existing_node_ids or set()
        new_nodes = [n for n in plan.nodes if n.node_id not in skip_ids]
        if not new_nodes:
            return
        async with self._session_factory() as session, begin_write_transaction(session):
            for node in new_nodes:
                db_id = make_task_node_db_id(job_id, node.node_id)
                if await session.get(TaskNode, db_id) is not None:
                    continue
                session.add(
                    TaskNode(
                        id=db_id,
                        job_id=job_id,
                        role_title=node.specialist.role_title,
                        spec_json={
                            "logical_node_id": node.node_id,
                            "specialist": node.specialist.model_dump(mode="json"),
                        },
                        depends_on_json=list(node.depends_on),
                        status=TaskNodeStatus.PENDING.value,
                        attempt_count=0,
                        created_at=now,
                    )
                )
            session.add(
                JobEvent(
                    job_id=job_id,
                    event_type="DAG_PLANNED",
                    message=f"Planned {len(plan.nodes)} nodes ({plan.triage.complexity.value})",
                    metadata_json={
                        "complexity": plan.triage.complexity.value,
                        "node_ids": [n.node_id for n in plan.nodes],
                    },
                    created_at=now,
                )
            )

    async def _persist_replacement_nodes(
        self,
        *,
        job_id: str,
        failed_node_id: str,
        replacement_nodes: list[TaskNodeSpec],
        replan_attempt: int,
    ) -> None:
        now = utc_now()
        failed_db_id = make_task_node_db_id(job_id, failed_node_id)
        async with self._session_factory() as session, begin_write_transaction(session):
            for node in replacement_nodes:
                db_id = make_task_node_db_id(job_id, node.node_id)
                session.add(
                    TaskNode(
                        id=db_id,
                        job_id=job_id,
                        role_title=node.specialist.role_title,
                        spec_json={
                            "logical_node_id": node.node_id,
                            "specialist": node.specialist.model_dump(mode="json"),
                        },
                        depends_on_json=list(node.depends_on),
                        status=TaskNodeStatus.PENDING.value,
                        attempt_count=0,
                        reassigned_from=failed_db_id,
                        created_at=now,
                    )
                )
            session.add(
                JobEvent(
                    job_id=job_id,
                    event_type="DAG_REPLANNED",
                    message=f"Replanned failed node '{failed_node_id}' (attempt {replan_attempt})",
                    metadata_json={
                        "failed_node_id": failed_node_id,
                        "replacement_node_ids": [n.node_id for n in replacement_nodes],
                    },
                    created_at=now,
                )
            )

    async def _mark_node_state(
        self,
        *,
        job_id: str,
        node_id: str,
        status: TaskNodeStatus,
        summary: str | None = None,
        completed_output: SpecialistOutput | None = None,
        event_type: str | None = None,
        event_message: str | None = None,
        increment_attempt: bool = False,
    ) -> None:
        now = utc_now()
        db_id = make_task_node_db_id(job_id, node_id)
        values: dict[str, object] = {"status": status.value}
        if summary is not None:
            values["output_summary"] = summary[:2000]
        elif status == TaskNodeStatus.RUNNING:
            values["output_summary"] = None
        if status in (TaskNodeStatus.COMPLETED, TaskNodeStatus.FAILED, TaskNodeStatus.CANCELLED):
            values["completed_at"] = now
        elif status == TaskNodeStatus.RUNNING:
            values["completed_at"] = None
        if increment_attempt:
            values["attempt_count"] = TaskNode.attempt_count + 1

        async with self._session_factory() as session, begin_write_transaction(session):
            if completed_output is not None:
                row = await session.get(TaskNode, db_id)
                if row is not None:
                    merged_spec = dict(row.spec_json or {})
                    merged_spec["completed_output"] = sanitize_json_payload(
                        completed_output.model_dump(mode="json"),
                        self._settings.active_secrets(),
                    )
                    values["spec_json"] = merged_spec
            await session.execute(update(TaskNode).where(TaskNode.id == db_id).values(**values))
            if event_type is not None:
                session.add(
                    JobEvent(
                        job_id=job_id,
                        event_type=event_type,
                        message=event_message or event_type,
                        metadata_json={"node_id": node_id, "status": status.value},
                        created_at=now,
                    )
                )

    async def execute_plan(
        self,
        *,
        job_id: str,
        prompt: str,
        plan: TaskDAGPlan,
        cancel_event: asyncio.Event | None = None,
        pre_completed_outputs: Mapping[str, SpecialistOutput] | None = None,
        existing_node_ids: set[str] | None = None,
        on_plan_updated: Callable[[TaskDAGPlan], Awaitable[None]] | None = None,
    ) -> DAGExecutionResult:
        """Execute validated TaskDAGPlan respecting concurrency caps, deps, and cancellation."""
        validate_dag_plan(plan, registry=self._registry, settings=self._settings)
        await self._persist_initial_nodes(
            job_id=job_id, plan=plan, existing_node_ids=existing_node_ids
        )

        nodes_by_id: dict[str, TaskNodeSpec] = {n.node_id: n for n in plan.nodes}
        completed_outputs: dict[str, SpecialistOutput] = dict(pre_completed_outputs or {})
        pending_ids: deque[str] = deque(
            n.node_id for n in plan.nodes if n.node_id not in completed_outputs
        )
        recovered_failures: dict[str, str] = {}
        failed_nodes: dict[str, str] = {}
        cancelled_nodes: list[str] = []
        timings: dict[str, NodeTimingRecord] = {
            nid: NodeTimingRecord(node_id=nid, status=TaskNodeStatus.COMPLETED.value)
            for nid in completed_outputs
        }
        started_times: dict[str, datetime] = {}
        running_tasks: dict[
            asyncio.Task[tuple[str, SpecialistOutput, NodeTimingRecord]], str
        ] = {}

        semaphore = asyncio.Semaphore(self._settings.max_concurrent_specialists)
        internal_cancel = asyncio.Event()
        secrets = self._settings.active_secrets()
        replans_used = 0
        fatal_abort = False

        def _is_cancelled() -> bool:
            return internal_cancel.is_set() or (cancel_event is not None and cancel_event.is_set())

        async def _run_branch(
            spec_node: TaskNodeSpec,
        ) -> tuple[str, SpecialistOutput, NodeTimingRecord]:
            nid = spec_node.node_id
            async with semaphore:
                if _is_cancelled():
                    raise SpecialistCancelledError(f"Branch '{nid}' cancelled while queued.")
                started_at = utc_now()
                started_times[nid] = started_at
                await self._mark_node_state(
                    job_id=job_id,
                    node_id=nid,
                    status=TaskNodeStatus.RUNNING,
                    event_type="NODE_STARTED",
                    event_message=f"Started {spec_node.specialist.role_title}",
                    increment_attempt=True,
                )
                upstream = {
                    dep: completed_outputs[dep]
                    for dep in spec_node.depends_on
                    if dep in completed_outputs
                }
                merged_cancel = internal_cancel if cancel_event is None else cancel_event
                try:
                    async with self._session_factory() as exec_session:
                        output = await self._runner.execute_node(
                            exec_session,
                            job_id=job_id,
                            node_id=nid,
                            spec=spec_node.specialist,
                            prompt=prompt,
                            upstream_outputs=upstream,
                            cancel_event=merged_cancel,
                        )
                    completed_at = utc_now()
                    await self._mark_node_state(
                        job_id=job_id,
                        node_id=nid,
                        status=TaskNodeStatus.COMPLETED,
                        summary=output.summary,
                        completed_output=output,
                        event_type="NODE_COMPLETED",
                        event_message=f"Completed {spec_node.specialist.role_title}",
                    )
                    timing = NodeTimingRecord(
                        node_id=nid,
                        status=TaskNodeStatus.COMPLETED.value,
                        started_at=started_at,
                        completed_at=completed_at,
                    )
                    return nid, output, timing
                except (asyncio.CancelledError, SpecialistCancelledError):
                    raise
                except Exception as exc:
                    completed_at = utc_now()
                    safe_err = redact_secrets(str(exc), secrets)
                    await self._mark_node_state(
                        job_id=job_id,
                        node_id=nid,
                        status=TaskNodeStatus.FAILED,
                        summary=safe_err,
                        event_type="NODE_FAILED",
                        event_message=f"Failed {nid}: {safe_err[:200]}",
                    )
                    timings[nid] = NodeTimingRecord(
                        node_id=nid,
                        status=TaskNodeStatus.FAILED.value,
                        started_at=started_at,
                        completed_at=completed_at,
                    )
                    raise

        cancel_wait_task: asyncio.Task[bool] | None = (
            asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        )
        try:
            while pending_ids or running_tasks:
                if _is_cancelled():
                    fatal_abort = True
                    break

                next_pending: deque[str] = deque()
                while pending_ids:
                    nid = pending_ids.popleft()
                    spec_node = nodes_by_id[nid]
                    blocked_by = [
                        d
                        for d in spec_node.depends_on
                        if d in failed_nodes or d in cancelled_nodes
                    ]
                    if blocked_by:
                        cancelled_nodes.append(nid)
                        await self._mark_node_state(
                            job_id=job_id,
                            node_id=nid,
                            status=TaskNodeStatus.CANCELLED,
                            summary=f"Blocked by upstream failure/cancellation: {blocked_by}",
                            event_type="NODE_CANCELLED",
                            event_message=f"Cancelled blocked dependent '{nid}'",
                        )
                        timings[nid] = NodeTimingRecord(
                            node_id=nid, status=TaskNodeStatus.CANCELLED.value
                        )
                        continue

                    if all(d in completed_outputs for d in spec_node.depends_on):
                        task = asyncio.create_task(_run_branch(spec_node))
                        running_tasks[task] = nid
                    else:
                        next_pending.append(nid)

                pending_ids = next_pending
                if not running_tasks:
                    break

                wait_set: set[asyncio.Task[Any]] = set(running_tasks.keys())
                if cancel_wait_task is not None and not cancel_wait_task.done():
                    wait_set.add(cancel_wait_task)

                done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)

                if cancel_wait_task is not None and cancel_wait_task in done:
                    internal_cancel.set()
                    fatal_abort = True
                    break

                for finished in done:
                    nid = running_tasks.pop(finished)
                    try:
                        res_nid, output, timing = finished.result()
                        completed_outputs[res_nid] = output
                        timings[res_nid] = timing
                    except (asyncio.CancelledError, SpecialistCancelledError):
                        if nid not in cancelled_nodes:
                            cancelled_nodes.append(nid)
                        await self._mark_node_state(
                            job_id=job_id,
                            node_id=nid,
                            status=TaskNodeStatus.CANCELLED,
                            summary="Cancelled before completion",
                            event_type="NODE_CANCELLED",
                            event_message=f"Cancelled {nid}",
                        )
                        timings[nid] = NodeTimingRecord(
                            node_id=nid,
                            status=TaskNodeStatus.CANCELLED.value,
                            started_at=started_times.get(nid),
                            completed_at=utc_now(),
                        )
                        internal_cancel.set()
                        fatal_abort = True
                    except (BudgetExceededError, EmergencyStopError, UnauthorizedToolError) as exc:
                        failed_nodes[nid] = redact_secrets(str(exc), secrets)
                        internal_cancel.set()
                        fatal_abort = True
                    except Exception as exc:
                        safe_err = redact_secrets(str(exc), secrets)
                        can_try_replan = (
                            replans_used < self._settings.max_replans and not _is_cancelled()
                        )
                        replanned = False
                        if can_try_replan:
                            try:
                                async with self._session_factory() as replan_sess:
                                    merged_plan = TaskDAGPlan(
                                        plan_summary=plan.plan_summary,
                                        triage=plan.triage,
                                        nodes=list(nodes_by_id.values()),
                                    )
                                    replan_res = await self._lead.replan_on_failure(
                                        replan_sess,
                                        job_id=job_id,
                                        prompt=prompt,
                                        current_plan=merged_plan,
                                        failed_node_id=nid,
                                        failure_reason=safe_err,
                                        completed_outputs=completed_outputs,
                                        replan_attempt=replans_used,
                                    )
                                if replan_res is not None:
                                    patch, handoff_id = replan_res
                                    replans_used += 1
                                    await self._persist_replacement_nodes(
                                        job_id=job_id,
                                        failed_node_id=nid,
                                        replacement_nodes=patch,
                                        replan_attempt=replans_used,
                                    )
                                    for p_node in patch:
                                        nodes_by_id[p_node.node_id] = p_node
                                        pending_ids.append(p_node.node_id)
                                    # Rewire pending downstream deps from failed -> handoff.
                                    for pend_id in pending_ids:
                                        pend_spec = nodes_by_id[pend_id]
                                        if nid in pend_spec.depends_on:
                                            rewired = [
                                                handoff_id if d == nid else d
                                                for d in pend_spec.depends_on
                                            ]
                                            nodes_by_id[pend_id] = pend_spec.model_copy(
                                                update={"depends_on": rewired}
                                            )
                                    if on_plan_updated is not None:
                                        updated_plan = TaskDAGPlan(
                                            plan_summary=plan.plan_summary,
                                            triage=plan.triage,
                                            nodes=[
                                                spec_item
                                                for node_key, spec_item in nodes_by_id.items()
                                                if node_key != nid
                                                and node_key not in recovered_failures
                                            ],
                                        )
                                        await on_plan_updated(updated_plan)
                                    recovered_failures[nid] = (
                                        f"{safe_err} -> replaced by {handoff_id}"
                                    )
                                    replanned = True
                            except Exception as replan_exc:
                                safe_err = (
                                    f"{safe_err} | Replan failed: "
                                    f"{redact_secrets(str(replan_exc), secrets)}"
                                )
                        if not replanned:
                            failed_nodes[nid] = safe_err

                if fatal_abort:
                    break
        finally:
            if cancel_wait_task is not None and not cancel_wait_task.done():
                cancel_wait_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cancel_wait_task

            if running_tasks:
                for task in running_tasks:
                    task.cancel()
                results = await asyncio.gather(*running_tasks.keys(), return_exceptions=True)
                for task_nid, res_item in zip(running_tasks.values(), results, strict=True):
                    if (
                        isinstance(res_item, BaseException)
                        and task_nid not in failed_nodes
                        and task_nid not in cancelled_nodes
                    ):
                        cancelled_nodes.append(task_nid)
                        await self._mark_node_state(
                            job_id=job_id,
                            node_id=task_nid,
                            status=TaskNodeStatus.CANCELLED,
                            summary="Cancelled during DAG abort",
                            event_type="NODE_CANCELLED",
                            event_message=f"Cancelled '{task_nid}' during abort",
                        )
                        timings[task_nid] = NodeTimingRecord(
                            node_id=task_nid,
                            status=TaskNodeStatus.CANCELLED.value,
                            started_at=started_times.get(task_nid),
                            completed_at=utc_now(),
                        )

            while pending_ids:
                rem_id = pending_ids.popleft()
                if rem_id not in cancelled_nodes:
                    cancelled_nodes.append(rem_id)
                await self._mark_node_state(
                    job_id=job_id,
                    node_id=rem_id,
                    status=TaskNodeStatus.CANCELLED,
                    summary="Cancelled before scheduling",
                    event_type="NODE_CANCELLED",
                    event_message=f"Cancelled pending node '{rem_id}'",
                )
                timings[rem_id] = NodeTimingRecord(
                    node_id=rem_id, status=TaskNodeStatus.CANCELLED.value
                )

        total_tokens = sum(out.tokens_used for out in completed_outputs.values())
        if fatal_abort and _is_cancelled():
            final_status: Literal["COMPLETED", "PARTIAL", "FAILED", "CANCELLED"] = "CANCELLED"
        elif not failed_nodes and not cancelled_nodes:
            final_status = "COMPLETED"
        elif completed_outputs:
            final_status = "PARTIAL"
        else:
            final_status = "FAILED"

        return DAGExecutionResult(
            job_id=job_id,
            status=final_status,
            completed_outputs=completed_outputs,
            recovered_failures=recovered_failures,
            failed_nodes=failed_nodes,
            cancelled_nodes=cancelled_nodes,
            timings=timings,
            replans_used=replans_used,
            total_tokens_used=total_tokens,
        )
