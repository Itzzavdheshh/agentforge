"""Durable database job queue, leases, heartbeats, orphan recovery, and TTL pruning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings, redact_secrets
from agentforge.jobs.budget import BudgetReservationService, EmergencyStopError
from agentforge.jobs.id_gen import generate_job_id
from agentforge.storage.db import begin_write_transaction, get_dialect_name
from agentforge.storage.enums import (
    ACTIVE_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    CallOutcome,
    FailureCategory,
    JobStatus,
    TaskNodeStatus,
)
from agentforge.storage.models import (
    OPERATOR_CONTROLS_ROW_ID,
    Job,
    JobEvent,
    ProviderUsageLedger,
    RuntimeState,
    TaskNode,
    utc_now,
)


class QueueFullError(RuntimeError):
    """Raised when MAX_QUEUED_JOBS capacity is full."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def build_claim_capacity_lock_query(*, use_for_update: bool) -> Any:
    """Construct dialect-aware serialization lock query for active job capacity checks."""
    stmt = select(RuntimeState).where(RuntimeState.id == OPERATOR_CONTROLS_ROW_ID)
    return stmt.with_for_update() if use_for_update else stmt


def build_claim_candidate_query(*, use_skip_locked: bool) -> Any:
    """Construct dialect-aware candidate query for the oldest QUEUED job."""
    stmt = (
        select(Job.id)
        .where(Job.status == JobStatus.QUEUED.value)
        .order_by(Job.created_at.asc())
        .limit(1)
    )
    return stmt.with_for_update(skip_locked=True) if use_skip_locked else stmt


class JobQueueService:
    """Manages job submission, atomic claiming, worker leases, recovery, and TTL cleanup."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._budget = BudgetReservationService(settings)

    async def enqueue_job(
        self,
        session: AsyncSession,
        *,
        prompt: str,
        mode: str = "multi_agent",
        model_profile: str = "default",
        idempotency_key: str | None = None,
        budget_tokens: int | None = None,
        budget_usd: float | None = None,
        now: datetime | None = None,
    ) -> tuple[Job, bool]:
        """Enqueue a new job (or return existing job on matching idempotency_key)."""
        current = _ensure_utc(now or utc_now())
        tok_limit = budget_tokens or self._settings.default_job_budget_tokens
        usd_limit = budget_usd or self._settings.default_job_budget_usd

        async with begin_write_transaction(session):
            if idempotency_key:
                existing = (
                    await session.execute(
                        select(Job).where(Job.idempotency_key == idempotency_key)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False

            op_row = await session.get(RuntimeState, OPERATOR_CONTROLS_ROW_ID)
            if self._settings.emergency_stop or (op_row is not None and op_row.emergency_stop):
                raise EmergencyStopError(
                    "New job submissions are paused due to operator EMERGENCY_STOP."
                )

            queued_count = int(
                (
                    await session.execute(
                        select(func.count(Job.id)).where(Job.status == JobStatus.QUEUED.value)
                    )
                ).scalar_one()
            )
            if queued_count >= self._settings.max_queued_jobs:
                raise QueueFullError(
                    f"Job queue is full ({queued_count}/{self._settings.max_queued_jobs} queued). "
                    "Please retry shortly."
                )

            job = Job(
                id=generate_job_id(),
                idempotency_key=idempotency_key,
                mode=mode,
                prompt=prompt,
                model_profile=model_profile,
                status=JobStatus.QUEUED.value,
                budget_tokens=tok_limit,
                budget_usd=usd_limit,
                expires_at=current + timedelta(hours=self._settings.retention_hours),
                created_at=current,
            )
            session.add(job)
            session.add(
                JobEvent(
                    job_id=job.id,
                    event_type="ENQUEUED",
                    message="Job accepted into durable queue",
                    metadata_json={"mode": mode, "idempotency_key": idempotency_key},
                    created_at=current,
                )
            )

        return job, True

    async def claim_next_job(
        self,
        session: AsyncSession,
        *,
        worker_id: str,
        lease_seconds: int | None = None,
        now: datetime | None = None,
    ) -> Job | None:
        """Atomically claim the oldest QUEUED job if active concurrency permits."""
        current = _ensure_utc(now or utc_now())
        lease_ttl = lease_seconds or self._settings.worker_lease_seconds
        lease_exp = current + timedelta(seconds=lease_ttl)
        use_skip_locked = get_dialect_name(session) != "sqlite"

        async with begin_write_transaction(session):
            if use_skip_locked:
                # Serialize active-capacity check across PostgreSQL MVCC snapshots so two
                # concurrent claims cannot both observe active_count < max_active_jobs.
                await session.execute(build_claim_capacity_lock_query(use_for_update=True))
            active_count = int(
                (
                    await session.execute(
                        select(func.count(Job.id)).where(Job.status.in_(ACTIVE_JOB_STATUSES))
                    )
                ).scalar_one()
            )
            if active_count >= self._settings.max_active_jobs:
                return None

            candidate_id = (
                await session.execute(build_claim_candidate_query(use_skip_locked=use_skip_locked))
            ).scalar_one_or_none()
            if candidate_id is None:
                return None

            upd = (
                update(Job)
                .where(Job.id == candidate_id, Job.status == JobStatus.QUEUED.value)
                .values(
                    status=JobStatus.CLAIMED.value,
                    worker_id=worker_id,
                    lease_expires_at=lease_exp,
                    heartbeat_at=current,
                    started_at=func.coalesce(Job.started_at, current),
                    attempt_count=Job.attempt_count + 1,
                )
            )
            res = cast(CursorResult[Any], await session.execute(upd))
            if res.rowcount != 1:
                return None

            session.add(
                JobEvent(
                    job_id=candidate_id,
                    event_type="CLAIMED",
                    message=f"Claimed by worker {worker_id}",
                    metadata_json={
                        "worker_id": worker_id,
                        "lease_expires_at": lease_exp.isoformat(),
                    },
                    created_at=current,
                )
            )
            claimed = await session.get(Job, candidate_id)
            return claimed

    async def renew_lease(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Renew worker lease & heartbeat iff this worker still owns the active job."""
        current = _ensure_utc(now or utc_now())
        lease_ttl = lease_seconds or self._settings.worker_lease_seconds
        lease_exp = current + timedelta(seconds=lease_ttl)

        async with begin_write_transaction(session):
            stmt = (
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.worker_id == worker_id,
                    Job.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(heartbeat_at=current, lease_expires_at=lease_exp)
            )
            res = cast(CursorResult[Any], await session.execute(stmt))
            return bool(res.rowcount == 1)

    async def update_job_stage(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        worker_id: str,
        status: JobStatus,
        final_answer: str | None = None,
        missing_gaps: list[str] | None = None,
        error_message: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Advance an owned job to a new lifecycle state cleanly."""
        current = _ensure_utc(now or utc_now())
        values: dict[str, Any] = {"status": status.value}
        if final_answer is not None:
            values["final_answer"] = final_answer
        if missing_gaps is not None:
            values["missing_gaps_json"] = missing_gaps
        if error_message is not None:
            values["error_message"] = redact_secrets(
                error_message, self._settings.active_secrets()
            )[:1000]
        if status.value in TERMINAL_JOB_STATUSES:
            values["completed_at"] = current
            values["worker_id"] = None
            values["lease_expires_at"] = None

        async with begin_write_transaction(session):
            res = cast(
                CursorResult[Any],
                await session.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.worker_id == worker_id)
                    .values(**values)
                ),
            )
            if res.rowcount != 1:
                return False
            session.add(
                JobEvent(
                    job_id=job_id,
                    event_type=f"STAGE_{status.value}",
                    message=f"Transitioned to {status.value}",
                    created_at=current,
                )
            )
            return True

    async def recover_orphaned_jobs(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
        resume_checkpointed: bool = False,
    ) -> list[dict[str, str]]:
        """Detect expired leases, settle orphaned PENDING_DISPATCH calls, and recover jobs."""
        current = _ensure_utc(now or utc_now())
        use_for_update = get_dialect_name(session) != "sqlite"
        recovered: list[dict[str, str]] = []

        async with begin_write_transaction(session):
            stmt = select(Job).where(
                Job.status.in_(ACTIVE_JOB_STATUSES),
                Job.lease_expires_at.is_not(None),
                Job.lease_expires_at < current,
            )
            if use_for_update:
                stmt = stmt.with_for_update(skip_locked=True)
            orphans = list((await session.execute(stmt)).scalars().all())

            for job in orphans:
                # 1. Convert any orphaned PENDING_DISPATCH ledger rows into UNCERTAIN_OUTCOME.
                pending_stmt = select(ProviderUsageLedger).where(
                    ProviderUsageLedger.job_id == job.id,
                    ProviderUsageLedger.outcome == CallOutcome.PENDING_DISPATCH.value,
                )
                if use_for_update:
                    pending_stmt = pending_stmt.with_for_update()
                pending_calls = list((await session.execute(pending_stmt)).scalars().all())

                uncertain_count = 0
                for call in pending_calls:
                    reserved_tok = call.reserved_tokens
                    reserved_usd = call.reserved_cost_usd
                    call.outcome = CallOutcome.UNCERTAIN_OUTCOME.value
                    call.reserved_tokens = 0
                    call.reserved_cost_usd = 0.0
                    call.actual_tokens = 0
                    call.actual_cost_usd = 0.0
                    call.uncertain_tokens = reserved_tok
                    call.uncertain_cost_usd = reserved_usd
                    call.error_category = FailureCategory.WORKER_CRASH_UNCERTAIN.value
                    call.error_message = (
                        "Worker lease expired before provider outcome committed; "
                        "conservatively marked UNCERTAIN_OUTCOME."
                    )
                    call.completed_at = current
                    uncertain_count += 1

                await session.flush()
                await self._budget._sync_job_counters(session, job)

                completed_nodes = int(
                    (
                        await session.execute(
                            select(func.count(TaskNode.id)).where(
                                TaskNode.job_id == job.id,
                                TaskNode.status == TaskNodeStatus.COMPLETED.value,
                            )
                        )
                    ).scalar_one()
                )
                has_pipeline_checkpoint = (
                    int(
                        (
                            await session.execute(
                                select(func.count(JobEvent.id)).where(
                                    JobEvent.job_id == job.id,
                                    JobEvent.event_type == "PIPELINE_PLAN_CHECKPOINT",
                                )
                            )
                        ).scalar_one()
                    )
                    > 0
                )

                within_attempts = job.attempt_count < self._settings.max_job_recovery_attempts
                can_requeue = within_attempts and (
                    (
                        job.status in (JobStatus.CLAIMED.value, JobStatus.PLANNING.value)
                        and completed_nodes == 0
                    )
                    or resume_checkpointed
                    or has_pipeline_checkpoint
                )

                old_status = job.status
                if can_requeue:
                    job.status = JobStatus.QUEUED.value
                    job.worker_id = None
                    job.lease_expires_at = None
                    job.heartbeat_at = None
                    outcome_action = "REQUEUED"
                else:
                    job.status = JobStatus.INTERRUPTED.value
                    job.worker_id = None
                    job.lease_expires_at = None
                    job.heartbeat_at = None
                    job.completed_at = current
                    gaps = list(job.missing_gaps_json or [])
                    gaps.append(
                        f"Worker lease expired during {old_status}; preserved {completed_nodes} "
                        f"completed nodes and marked {uncertain_count} in-flight calls uncertain."
                    )
                    job.missing_gaps_json = gaps
                    job.error_message = "Job interrupted by worker lease expiration."
                    outcome_action = "INTERRUPTED"

                session.add(
                    JobEvent(
                        job_id=job.id,
                        event_type=f"ORPHAN_RECOVERY_{outcome_action}",
                        message=(
                            f"Recovered orphan from {old_status} -> {job.status} "
                            f"(uncertain_calls={uncertain_count})"
                        ),
                        metadata_json={
                            "previous_status": old_status,
                            "new_status": job.status,
                            "uncertain_calls": uncertain_count,
                            "preserved_completed_nodes": completed_nodes,
                            "has_pipeline_checkpoint": has_pipeline_checkpoint,
                        },
                        created_at=current,
                    )
                )
                recovered.append(
                    {
                        "job_id": job.id,
                        "previous_status": old_status,
                        "new_status": job.status,
                    }
                )

        return recovered

    async def requeue_interrupted_job(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        reason: str = "Checkpoint-preserving job resume requested.",
        now: datetime | None = None,
    ) -> bool:
        """Transition an INTERRUPTED job back to QUEUED while keeping all checkpoints intact."""
        current = _ensure_utc(now or utc_now())
        safe_reason = redact_secrets(reason.strip(), self._settings.active_secrets())[:500]
        async with begin_write_transaction(session):
            upd = (
                update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.INTERRUPTED.value)
                .values(
                    status=JobStatus.QUEUED.value,
                    worker_id=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                    completed_at=None,
                    error_message=None,
                )
            )
            res = cast(CursorResult[Any], await session.execute(upd))
            if res.rowcount != 1:
                return False
            session.add(
                JobEvent(
                    job_id=job_id,
                    event_type="JOB_RESUMED_REQUEUED",
                    message=safe_reason or "Resumed interrupted job into QUEUED",
                    created_at=current,
                )
            )
            return True

    async def requeue_resumable_job(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        max_attempts: int,
        reason: str = "Checkpoint-preserving partial/failed retry requested.",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically requeue PARTIAL/INTERRUPTED/FAILED work while keeping completed branches."""
        current = _ensure_utc(now or utc_now())
        use_for_update = get_dialect_name(session) != "sqlite"
        safe_reason = redact_secrets(reason.strip(), self._settings.active_secrets())[:500]
        allowed_statuses = (
            JobStatus.PARTIAL.value,
            JobStatus.INTERRUPTED.value,
            JobStatus.FAILED.value,
        )

        async with begin_write_transaction(session):
            ctrl_stmt = select(RuntimeState).where(RuntimeState.id == OPERATOR_CONTROLS_ROW_ID)
            if use_for_update:
                ctrl_stmt = ctrl_stmt.with_for_update()
            ctrl = (await session.execute(ctrl_stmt)).scalar_one_or_none()
            if self._settings.emergency_stop or (ctrl is not None and ctrl.emergency_stop):
                raise EmergencyStopError(
                    "Operator EMERGENCY_STOP is active; job retries are paused."
                )

            queued_count = int(
                (
                    await session.execute(
                        select(func.count(Job.id)).where(Job.status == JobStatus.QUEUED.value)
                    )
                ).scalar_one()
            )
            if queued_count >= self._settings.max_queued_jobs:
                raise QueueFullError(
                    f"Queue capacity reached ({queued_count}/{self._settings.max_queued_jobs}); "
                    "wait for queued tasks to drain before retrying."
                )

            job_stmt = select(Job).where(Job.id == job_id)
            if use_for_update:
                job_stmt = job_stmt.with_for_update()
            job = (await session.execute(job_stmt)).scalar_one_or_none()
            if job is None:
                return None

            if job.status not in allowed_statuses:
                return {
                    "requeued": False,
                    "reason": "not_resumable_status",
                    "status": job.status,
                    "attempt_count": job.attempt_count,
                }
            if job.attempt_count >= max_attempts:
                return {
                    "requeued": False,
                    "reason": "attempts_exhausted",
                    "status": job.status,
                    "attempt_count": job.attempt_count,
                }

            upd = (
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status.in_(allowed_statuses),
                    Job.attempt_count < max_attempts,
                )
                .values(
                    status=JobStatus.QUEUED.value,
                    worker_id=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                    completed_at=None,
                    error_message=None,
                )
            )
            res = cast(CursorResult[Any], await session.execute(upd))
            if res.rowcount != 1:
                return {
                    "requeued": False,
                    "reason": "concurrent_transition",
                    "status": job.status,
                    "attempt_count": job.attempt_count,
                }

            nodes = (
                await session.execute(select(TaskNode).where(TaskNode.job_id == job_id))
            ).scalars().all()
            preserved_completed = sum(
                1 for n in nodes if n.status == TaskNodeStatus.COMPLETED.value
            )
            retried_nodes = [
                str((n.spec_json or {}).get("logical_node_id") or n.id)
                for n in nodes
                if n.status != TaskNodeStatus.COMPLETED.value
            ]

            session.add(
                JobEvent(
                    job_id=job_id,
                    event_type="JOB_RESUMED_REQUEUED",
                    message=(
                        safe_reason
                        or (
                            f"Requeued {job.status} job into QUEUED "
                            f"(preserved_completed={preserved_completed}, "
                            f"recoverable_nodes={len(retried_nodes)})"
                        )
                    ),
                    metadata_json={
                        "previous_status": job.status,
                        "preserved_completed_nodes": preserved_completed,
                        "recoverable_nodes": retried_nodes,
                    },
                    created_at=current,
                )
            )
            return {
                "requeued": True,
                "previous_status": job.status,
                "status": JobStatus.QUEUED.value,
                "attempt_count": job.attempt_count,
                "preserved_completed_nodes": preserved_completed,
                "recoverable_nodes": retried_nodes,
            }

    async def prune_expired_data(
        self, session: AsyncSession, *, now: datetime | None = None
    ) -> dict[str, int]:
        """Prune expired terminal jobs/traces while keeping active 24h & pending ledger."""
        current = _ensure_utc(now or utc_now())
        retention_cutoff = current - timedelta(hours=self._settings.retention_hours)
        rolling_24h_cutoff = current - timedelta(hours=24)
        ledger_prune_cutoff = min(retention_cutoff, rolling_24h_cutoff)

        async with begin_write_transaction(session):
            # Protect any job that still has an unresolved PENDING_DISPATCH reservation.
            has_pending_call = exists().where(
                ProviderUsageLedger.job_id == Job.id,
                ProviderUsageLedger.outcome == CallOutcome.PENDING_DISPATCH.value,
            )
            del_jobs = (
                delete(Job)
                .where(
                    Job.expires_at <= current,
                    Job.status.in_(TERMINAL_JOB_STATUSES),
                    ~has_pending_call,
                )
            )
            jobs_res = cast(CursorResult[Any], await session.execute(del_jobs))

            del_ledger = delete(ProviderUsageLedger).where(
                ProviderUsageLedger.outcome != CallOutcome.PENDING_DISPATCH.value,
                ProviderUsageLedger.created_at < ledger_prune_cutoff,
            )
            ledger_res = cast(CursorResult[Any], await session.execute(del_ledger))

            return {
                "deleted_jobs": int(jobs_res.rowcount or 0),
                "deleted_ledger_rows": int(ledger_res.rowcount or 0),
            }
