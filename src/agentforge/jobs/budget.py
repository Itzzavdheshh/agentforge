"""Atomic rolling-24h budget reservations, global lock-row serialization, and ledger settlement."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings
from agentforge.jobs.id_gen import generate_call_id
from agentforge.storage.db import begin_write_transaction, get_dialect_name
from agentforge.storage.enums import CallOutcome
from agentforge.storage.models import (
    GLOBAL_BUDGET_LOCK_ROW_ID,
    OPERATOR_CONTROLS_ROW_ID,
    Job,
    ProviderUsageLedger,
    RuntimeState,
    utc_now,
)


class EmergencyStopError(RuntimeError):
    """Raised when operator EMERGENCY_STOP prevents new expensive work."""


class BudgetExceededError(RuntimeError):
    """Raised when a per-job or rolling 24h global budget limit would be exceeded."""


@dataclass(frozen=True, slots=True)
class RollingBudgetSummary:
    """Ledger-derived rolling 24h (plus unresolved PENDING_DISPATCH) usage totals."""

    reserved_tokens: int
    actual_tokens: int
    uncertain_tokens: int
    reserved_cost_usd: float
    actual_cost_usd: float
    uncertain_cost_usd: float

    @property
    def total_tokens(self) -> int:
        return self.reserved_tokens + self.actual_tokens + self.uncertain_tokens

    @property
    def total_cost_usd(self) -> float:
        return self.reserved_cost_usd + self.actual_cost_usd + self.uncertain_cost_usd


@dataclass(frozen=True, slots=True)
class ReservationReceipt:
    """Issued when a provider call successfully reserves budget and enters PENDING_DISPATCH."""

    call_id: str
    job_id: str
    reserved_tokens: int
    reserved_cost_usd: float
    created_at: datetime


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def build_global_lock_query(*, use_for_update: bool) -> Any:
    """Construct the singleton global budget-lock row query."""
    stmt = select(RuntimeState).where(RuntimeState.id == GLOBAL_BUDGET_LOCK_ROW_ID)
    return stmt.with_for_update() if use_for_update else stmt


def build_job_lock_query(job_id: str, *, use_for_update: bool) -> Any:
    """Construct the per-job budget-lock query."""
    stmt = select(Job).where(Job.id == job_id)
    return stmt.with_for_update() if use_for_update else stmt


class BudgetReservationService:
    """Manages race-safe atomic budget reservations and single-bucket ledger settlement."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def get_rolling_24h_summary(
        self, session: AsyncSession, *, now: datetime | None = None
    ) -> RollingBudgetSummary:
        """Read rolling 24h (+ unresolved PENDING_DISPATCH) usage directly from the ledger."""
        current = _ensure_utc(now or utc_now())
        cutoff_24h = current - timedelta(hours=24)
        stmt = select(
            func.coalesce(func.sum(ProviderUsageLedger.reserved_tokens), 0),
            func.coalesce(func.sum(ProviderUsageLedger.actual_tokens), 0),
            func.coalesce(func.sum(ProviderUsageLedger.uncertain_tokens), 0),
            func.coalesce(func.sum(ProviderUsageLedger.reserved_cost_usd), 0.0),
            func.coalesce(func.sum(ProviderUsageLedger.actual_cost_usd), 0.0),
            func.coalesce(func.sum(ProviderUsageLedger.uncertain_cost_usd), 0.0),
        ).where(
            or_(
                ProviderUsageLedger.outcome == CallOutcome.PENDING_DISPATCH.value,
                ProviderUsageLedger.created_at >= cutoff_24h,
            )
        )
        row = (await session.execute(stmt)).one()
        return RollingBudgetSummary(
            reserved_tokens=int(row[0]),
            actual_tokens=int(row[1]),
            uncertain_tokens=int(row[2]),
            reserved_cost_usd=float(row[3]),
            actual_cost_usd=float(row[4]),
            uncertain_cost_usd=float(row[5]),
        )

    async def get_job_usage_summary(
        self, session: AsyncSession, *, job_id: str
    ) -> RollingBudgetSummary:
        """Read cumulative job usage directly from `provider_usage_ledger`."""
        stmt = select(
            func.coalesce(func.sum(ProviderUsageLedger.reserved_tokens), 0),
            func.coalesce(func.sum(ProviderUsageLedger.actual_tokens), 0),
            func.coalesce(func.sum(ProviderUsageLedger.uncertain_tokens), 0),
            func.coalesce(func.sum(ProviderUsageLedger.reserved_cost_usd), 0.0),
            func.coalesce(func.sum(ProviderUsageLedger.actual_cost_usd), 0.0),
            func.coalesce(func.sum(ProviderUsageLedger.uncertain_cost_usd), 0.0),
        ).where(ProviderUsageLedger.job_id == job_id)
        row = (await session.execute(stmt)).one()
        return RollingBudgetSummary(
            reserved_tokens=int(row[0]),
            actual_tokens=int(row[1]),
            uncertain_tokens=int(row[2]),
            reserved_cost_usd=float(row[3]),
            actual_cost_usd=float(row[4]),
            uncertain_cost_usd=float(row[5]),
        )

    async def _sync_job_counters(self, session: AsyncSession, job: Job) -> None:
        summary = await self.get_job_usage_summary(session, job_id=job.id)
        job.reserved_tokens = summary.reserved_tokens
        job.actual_tokens = summary.actual_tokens
        job.uncertain_tokens = summary.uncertain_tokens
        job.reserved_cost_usd = summary.reserved_cost_usd
        job.actual_cost_usd = summary.actual_cost_usd
        job.uncertain_cost_usd = summary.uncertain_cost_usd

    async def reserve_call(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        provider: str,
        model: str,
        request_hash: str,
        estimate_tokens: int,
        estimate_cost_usd: float,
        now: datetime | None = None,
    ) -> ReservationReceipt:
        """Atomically lock global & job budgets, verify headroom, and insert PENDING_DISPATCH."""
        if estimate_tokens <= 0 or estimate_cost_usd < 0.0:
            raise ValueError("estimate_tokens must be positive and estimate_cost_usd non-negative")

        current = _ensure_utc(now or utc_now())
        dialect = get_dialect_name(session)
        use_for_update = dialect != "sqlite"

        async with begin_write_transaction(session):
            # 1. Lock global singleton lock row BEFORE reading rolling sums (PostgreSQL FOR UPDATE;
            #    SQLite serializes via BEGIN IMMEDIATE).
            lock_row = (
                await session.execute(build_global_lock_query(use_for_update=use_for_update))
            ).scalar_one_or_none()
            if lock_row is None:
                raise RuntimeError("Missing singleton global_24h_budget lock row in runtime_state")

            # 2. Check operator EMERGENCY_STOP before dispatching expensive work.
            op_row = await session.get(RuntimeState, OPERATOR_CONTROLS_ROW_ID)
            if self._settings.emergency_stop or (op_row is not None and op_row.emergency_stop):
                raise EmergencyStopError(
                    "New provider dispatches are paused due to operator EMERGENCY_STOP."
                )

            # 3. Lock target job row (consistent lock ordering: global -> job).
            job = (
                await session.execute(build_job_lock_query(job_id, use_for_update=use_for_update))
            ).scalar_one_or_none()
            if job is None:
                raise KeyError(f"Job not found for budget reservation: {job_id}")

            # 4. Derive rolling global usage & per-job usage directly from provider_usage_ledger.
            global_summary = await self.get_rolling_24h_summary(session, now=current)
            if (
                global_summary.total_tokens + estimate_tokens
                > self._settings.global_24h_budget_tokens
            ):
                raise BudgetExceededError("Rolling 24-hour global token budget would be exceeded.")
            if (
                global_summary.total_cost_usd + estimate_cost_usd
                > self._settings.global_24h_budget_usd + 1e-12
            ):
                raise BudgetExceededError(
                    "Rolling 24-hour global spending limit would be exceeded."
                )

            job_summary = await self.get_job_usage_summary(session, job_id=job_id)
            if job_summary.total_tokens + estimate_tokens > job.budget_tokens:
                raise BudgetExceededError("Per-job token budget would be exceeded.")
            if job_summary.total_cost_usd + estimate_cost_usd > job.budget_usd + 1e-12:
                raise BudgetExceededError("Per-job spending budget would be exceeded.")

            # 5. Insert PENDING_DISPATCH reservation row and sync job counters atomically.
            call_id = generate_call_id()
            ledger_entry = ProviderUsageLedger(
                call_id=call_id,
                job_id=job_id,
                task_id=task_id,
                provider=provider,
                model=model,
                request_hash=request_hash,
                outcome=CallOutcome.PENDING_DISPATCH.value,
                reserved_tokens=estimate_tokens,
                reserved_cost_usd=estimate_cost_usd,
                actual_tokens=0,
                actual_cost_usd=0.0,
                uncertain_tokens=0,
                uncertain_cost_usd=0.0,
                created_at=current,
            )
            session.add(ledger_entry)
            await session.flush()
            await self._sync_job_counters(session, job)

        return ReservationReceipt(
            call_id=call_id,
            job_id=job_id,
            reserved_tokens=estimate_tokens,
            reserved_cost_usd=estimate_cost_usd,
            created_at=current,
        )

    async def settle_succeeded(
        self,
        session: AsyncSession,
        *,
        call_id: str,
        actual_tokens: int,
        actual_cost_usd: float,
        now: datetime | None = None,
    ) -> None:
        """Move reservation cleanly into the `actual` bucket on confirmed 200 OK completion."""
        if actual_tokens < 0 or actual_cost_usd < 0.0:
            raise ValueError("actual usage values must be non-negative")
        current = _ensure_utc(now or utc_now())
        use_for_update = get_dialect_name(session) != "sqlite"

        async with begin_write_transaction(session):
            stmt = select(ProviderUsageLedger).where(ProviderUsageLedger.call_id == call_id)
            if use_for_update:
                stmt = stmt.with_for_update()
            entry = (await session.execute(stmt)).scalar_one_or_none()
            if entry is None:
                raise KeyError(f"Usage ledger call_id not found: {call_id}")
            if entry.outcome != CallOutcome.PENDING_DISPATCH.value:
                return

            job = (
                await session.execute(
                    build_job_lock_query(entry.job_id, use_for_update=use_for_update)
                )
            ).scalar_one_or_none()

            entry.outcome = CallOutcome.SUCCEEDED.value
            entry.reserved_tokens = 0
            entry.reserved_cost_usd = 0.0
            entry.actual_tokens = actual_tokens
            entry.actual_cost_usd = actual_cost_usd
            entry.uncertain_tokens = 0
            entry.uncertain_cost_usd = 0.0
            entry.completed_at = current
            await session.flush()
            if job is not None:
                await self._sync_job_counters(session, job)

    async def settle_unbilled_release(
        self,
        session: AsyncSession,
        *,
        call_id: str,
        outcome: CallOutcome,
        error_category: str,
        error_message: str,
        now: datetime | None = None,
    ) -> None:
        """Release reservation (0 in all buckets) ONLY for verified-unbilled failures."""
        if outcome not in (
            CallOutcome.PRE_DISPATCH_FAILURE,
            CallOutcome.CONFIRMED_PROVIDER_FAILURE,
            CallOutcome.RATE_LIMITED,
        ):
            raise ValueError(f"Outcome {outcome} is not eligible for unbilled release")

        current = _ensure_utc(now or utc_now())
        use_for_update = get_dialect_name(session) != "sqlite"

        async with begin_write_transaction(session):
            stmt = select(ProviderUsageLedger).where(ProviderUsageLedger.call_id == call_id)
            if use_for_update:
                stmt = stmt.with_for_update()
            entry = (await session.execute(stmt)).scalar_one_or_none()
            if entry is None:
                raise KeyError(f"Usage ledger call_id not found: {call_id}")
            if entry.outcome != CallOutcome.PENDING_DISPATCH.value:
                return

            job = (
                await session.execute(
                    build_job_lock_query(entry.job_id, use_for_update=use_for_update)
                )
            ).scalar_one_or_none()

            entry.outcome = outcome.value
            entry.reserved_tokens = 0
            entry.reserved_cost_usd = 0.0
            entry.actual_tokens = 0
            entry.actual_cost_usd = 0.0
            entry.uncertain_tokens = 0
            entry.uncertain_cost_usd = 0.0
            entry.error_category = error_category
            entry.error_message = error_message[:1000]
            entry.completed_at = current
            await session.flush()
            if job is not None:
                await self._sync_job_counters(session, job)

    async def settle_uncertain(
        self,
        session: AsyncSession,
        *,
        call_id: str,
        outcome: CallOutcome,
        error_category: str,
        error_message: str,
        now: datetime | None = None,
    ) -> None:
        """Move reserved exposure conservatively into `uncertain` when billing status is unknown."""
        if outcome not in (CallOutcome.TIMEOUT_UNCERTAIN, CallOutcome.UNCERTAIN_OUTCOME):
            raise ValueError(f"Invalid uncertain outcome: {outcome}")

        current = _ensure_utc(now or utc_now())
        use_for_update = get_dialect_name(session) != "sqlite"

        async with begin_write_transaction(session):
            stmt = select(ProviderUsageLedger).where(ProviderUsageLedger.call_id == call_id)
            if use_for_update:
                stmt = stmt.with_for_update()
            entry = (await session.execute(stmt)).scalar_one_or_none()
            if entry is None:
                raise KeyError(f"Usage ledger call_id not found: {call_id}")
            if entry.outcome != CallOutcome.PENDING_DISPATCH.value:
                return

            job = (
                await session.execute(
                    build_job_lock_query(entry.job_id, use_for_update=use_for_update)
                )
            ).scalar_one_or_none()

            reserved_tok = entry.reserved_tokens
            reserved_usd = entry.reserved_cost_usd
            entry.outcome = outcome.value
            entry.reserved_tokens = 0
            entry.reserved_cost_usd = 0.0
            entry.actual_tokens = 0
            entry.actual_cost_usd = 0.0
            entry.uncertain_tokens = reserved_tok
            entry.uncertain_cost_usd = reserved_usd
            entry.error_category = error_category
            entry.error_message = error_message[:1000]
            entry.completed_at = current
            await session.flush()
            if job is not None:
                await self._sync_job_counters(session, job)
