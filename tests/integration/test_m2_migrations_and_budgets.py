"""Integration tests for Alembic, CSPRNG IDs, rolling 24h lock-row budgets, and pruning."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from agentforge.config import Settings
from agentforge.jobs.budget import BudgetExceededError, BudgetReservationService
from agentforge.jobs.id_gen import generate_job_id
from agentforge.jobs.queue import JobQueueService
from agentforge.storage.db import (
    create_db_engine,
    create_session_factory,
    ensure_schema_and_seed,
)
from agentforge.storage.enums import CallOutcome, FailureCategory, JobStatus
from agentforge.storage.models import (
    GLOBAL_BUDGET_LOCK_ROW_ID,
    OPERATOR_CONTROLS_ROW_ID,
    ProviderUsageLedger,
    RuntimeState,
)


def _alembic_config(db_url: str) -> Config:
    root_dir = Path(__file__).resolve().parents[2]
    cfg = Config(str(root_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(root_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_alembic_upgrade_downgrade_upgrade_and_seed(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    cfg = _alembic_config(db_url)

    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    async def _verify() -> None:
        engine = create_db_engine(db_url)
        try:
            async with engine.connect() as conn:
                tables = await conn.run_sync(lambda sc: inspect(sc).get_table_names())
            assert {"runtime_state", "jobs", "provider_usage_ledger", "task_nodes"}.issubset(
                set(tables)
            )
            sf = create_session_factory(engine)
            async with sf() as session:
                lock_row = await session.get(RuntimeState, GLOBAL_BUDGET_LOCK_ROW_ID)
                op_row = await session.get(RuntimeState, OPERATOR_CONTROLS_ROW_ID)
                assert lock_row is not None
                assert op_row is not None
                assert op_row.emergency_stop is False
        finally:
            await engine.dispose()

    asyncio.run(_verify())


def test_csprng_job_ids_are_unpredictable_and_unique() -> None:
    ids = {generate_job_id() for _ in range(100)}
    assert len(ids) == 100
    assert all(len(jid) == 32 for jid in ids)


async def test_idempotency_key_deduplicates_job_creation(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'idem.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(database_url=db_url)
    queue = JobQueueService(settings)

    try:
        async with sf() as s1:
            job1, created1 = await queue.enqueue_job(
                s1, prompt="Analyze solar markets", idempotency_key="req-abc-1"
            )
        async with sf() as s2:
            job2, created2 = await queue.enqueue_job(
                s2, prompt="Analyze solar markets", idempotency_key="req-abc-1"
            )
        assert created1 is True
        assert created2 is False
        assert job1.id == job2.id
    finally:
        await engine.dispose()


async def test_concurrent_budget_reservations_respect_global_and_job_ceilings(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'race_budget.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        global_24h_budget_tokens=250,
        global_24h_budget_usd=10.0,
        default_job_budget_tokens=200,
    )
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)

    try:
        async with sf() as s:
            job_a, _ = await queue.enqueue_job(s, prompt="Job A", budget_tokens=200)
            job_b, _ = await queue.enqueue_job(s, prompt="Job B", budget_tokens=200)

        async def _try_reserve(target_job_id: str, idx: int) -> bool:
            async with sf() as s:
                try:
                    await budget.reserve_call(
                        s,
                        job_id=target_job_id,
                        task_id=None,
                        provider="gemini",
                        model="gemini-2.5-flash",
                        request_hash=f"hash_{idx}",
                        estimate_tokens=80,
                        estimate_cost_usd=0.01,
                    )
                    return True
                except BudgetExceededError:
                    return False

        # 6 concurrent attempts of 80 tokens each (=480) racing against 250 global / 200 job cap.
        results = await asyncio.gather(
            _try_reserve(job_a.id, 1),
            _try_reserve(job_a.id, 2),
            _try_reserve(job_a.id, 3),
            _try_reserve(job_b.id, 4),
            _try_reserve(job_b.id, 5),
            _try_reserve(job_b.id, 6),
        )
        # At most 3 reservations of 80 tokens (=240 <= 250) can succeed globally,
        # and at most 2 per job (2*80=160 <= 200).
        assert sum(results) == 3

        async with sf() as s:
            g_summary = await budget.get_rolling_24h_summary(s)
            a_summary = await budget.get_job_usage_summary(s, job_id=job_a.id)
            b_summary = await budget.get_job_usage_summary(s, job_id=job_b.id)
            assert g_summary.reserved_tokens == 240
            assert g_summary.total_tokens <= 250
            assert a_summary.total_tokens <= 200
            assert b_summary.total_tokens <= 200
    finally:
        await engine.dispose()


async def test_rolling_24h_window_ages_resolved_rows_but_keeps_old_pending_dispatch(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'rolling.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        global_24h_budget_tokens=400,
        global_24h_budget_usd=5.0,
        retention_hours=1,
    )
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)
    now = datetime(2026, 11, 29, 18, 0, tzinfo=UTC)

    try:
        # 1. Resolved SUCCEEDED call 30h ago -> outside rolling 24h budget at T=-2h & T=now.
        async with sf() as s:
            old_done_job, _ = await queue.enqueue_job(
                s, prompt="Old completed", now=now - timedelta(hours=30)
            )
            r_old = await budget.reserve_call(
                s,
                job_id=old_done_job.id,
                task_id=None,
                provider="gemini",
                model="gemini-2.5-flash",
                request_hash="old_done",
                estimate_tokens=200,
                estimate_cost_usd=0.05,
                now=now - timedelta(hours=30),
            )
            await budget.settle_succeeded(
                s,
                call_id=r_old.call_id,
                actual_tokens=200,
                actual_cost_usd=0.05,
                now=now - timedelta(hours=30),
            )
            await queue.claim_next_job(s, worker_id="w1", now=now - timedelta(hours=30))
            await queue.update_job_stage(
                s,
                job_id=old_done_job.id,
                worker_id="w1",
                status=JobStatus.COMPLETED,
                final_answer="done",
                now=now - timedelta(hours=30),
            )

        # 2. Unresolved PENDING_DISPATCH created 25h ago -> MUST STILL COUNT!
        # (At T=-25h, old resolved 200 + 180 = 380 <= 400 cap; claim & keep EXECUTING.)
        async with sf() as s:
            old_pending_job, _ = await queue.enqueue_job(
                s, prompt="Old pending", now=now - timedelta(hours=25)
            )
            claimed_pend = await queue.claim_next_job(
                s, worker_id="w_pend", now=now - timedelta(hours=25)
            )
            assert claimed_pend is not None and claimed_pend.id == old_pending_job.id
            await budget.reserve_call(
                s,
                job_id=old_pending_job.id,
                task_id=None,
                provider="gemini",
                model="gemini-2.5-flash",
                request_hash="old_pend",
                estimate_tokens=180,
                estimate_cost_usd=0.02,
                now=now - timedelta(hours=25),
            )

        # 3. Resolved SUCCEEDED call 2h ago (expired under retention_hours=1, STILL <24h!).
        async with sf() as s:
            recent_job, _ = await queue.enqueue_job(
                s, prompt="Recent expired retention", now=now - timedelta(hours=2)
            )
            r_recent = await budget.reserve_call(
                s,
                job_id=recent_job.id,
                task_id=None,
                provider="gemini",
                model="gemini-2.5-flash",
                request_hash="recent_2h",
                estimate_tokens=90,
                estimate_cost_usd=0.01,
                now=now - timedelta(hours=2),
            )
            await budget.settle_succeeded(
                s,
                call_id=r_recent.call_id,
                actual_tokens=90,
                actual_cost_usd=0.01,
                now=now - timedelta(hours=2),
            )
            await queue.claim_next_job(s, worker_id="w2", now=now - timedelta(hours=2))
            await queue.update_job_stage(
                s,
                job_id=recent_job.id,
                worker_id="w2",
                status=JobStatus.COMPLETED,
                final_answer="done",
                now=now - timedelta(hours=2),
            )

        # Before pruning: 30h resolved (200) expired out;
        # 25h PENDING_DISPATCH (180) + 2h actual (90) = 270.
        async with sf() as s:
            summary_before = await budget.get_rolling_24h_summary(s, now=now)
            assert summary_before.reserved_tokens == 180
            assert summary_before.actual_tokens == 90
            assert summary_before.total_tokens == 270

        # Run TTL pruning with retention_hours=1 (< 24h!):
        async with sf() as s:
            prune_counts = await queue.prune_expired_data(s, now=now)
            # Both terminal jobs (old_done_job and recent_job) expired under retention_hours=1.
            assert prune_counts["deleted_jobs"] == 2
            # Only the 30h resolved ledger row may be deleted (1 row);
            # both the 2h resolved row and 25h PENDING_DISPATCH row MUST stay!
            assert prune_counts["deleted_ledger_rows"] == 1

        # After pruning, rolling 24h budget enforcement STILL sees 180 + 90 = 270 / 400!
        async with sf() as s:
            summary_after = await budget.get_rolling_24h_summary(s, now=now)
            assert summary_after.total_tokens == 270

        async with sf() as s:
            active_job, _ = await queue.enqueue_job(s, prompt="Check remaining cap", now=now)
            with pytest.raises(BudgetExceededError):
                await budget.reserve_call(
                    s,
                    job_id=active_job.id,
                    task_id=None,
                    provider="gemini",
                    model="gemini-2.5-flash",
                    request_hash="overflow",
                    estimate_tokens=140,
                    estimate_cost_usd=0.01,
                    now=now,
                )
    finally:
        await engine.dispose()


async def test_single_bucket_ledger_invariant_and_db_check_constraint(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'bucket.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(database_url=db_url)
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Bucket check")
            r1 = await budget.reserve_call(
                s,
                job_id=job.id,
                task_id=None,
                provider="gemini",
                model="gemini-2.5-flash",
                request_hash="h1",
                estimate_tokens=100,
                estimate_cost_usd=0.01,
            )
            await budget.settle_succeeded(
                s, call_id=r1.call_id, actual_tokens=60, actual_cost_usd=0.006
            )
            r2 = await budget.reserve_call(
                s,
                job_id=job.id,
                task_id=None,
                provider="gemini",
                model="gemini-2.5-flash",
                request_hash="h2",
                estimate_tokens=100,
                estimate_cost_usd=0.01,
            )
            await budget.settle_unbilled_release(
                s,
                call_id=r2.call_id,
                outcome=CallOutcome.RATE_LIMITED,
                error_category=FailureCategory.RATE_LIMIT.value,
                error_message="429",
            )
            r3 = await budget.reserve_call(
                s,
                job_id=job.id,
                task_id=None,
                provider="gemini",
                model="gemini-2.5-flash",
                request_hash="h3",
                estimate_tokens=100,
                estimate_cost_usd=0.01,
            )
            await budget.settle_uncertain(
                s,
                call_id=r3.call_id,
                outcome=CallOutcome.TIMEOUT_UNCERTAIN,
                error_category=FailureCategory.TIMEOUT_UNCERTAIN.value,
                error_message="timeout",
            )

            rows = (
                await s.execute(
                    select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == job.id)
                )
            ).scalars().all()
            for row in rows:
                non_zero_buckets = sum(
                    [
                        1 if (row.reserved_tokens > 0 or row.reserved_cost_usd > 0) else 0,
                        1 if (row.actual_tokens > 0 or row.actual_cost_usd > 0) else 0,
                        1 if (row.uncertain_tokens > 0 or row.uncertain_cost_usd > 0) else 0,
                    ]
                )
                assert non_zero_buckets <= 1

        # DB CHECK constraint rejects violating two buckets simultaneously.
        async with sf() as s:
            with pytest.raises(IntegrityError):
                s.add(
                    ProviderUsageLedger(
                        call_id="bad_bucket_row",
                        job_id=job.id,
                        provider="gemini",
                        model="gemini-2.5-flash",
                        request_hash="bad",
                        outcome=CallOutcome.SUCCEEDED.value,
                        reserved_tokens=10,
                        actual_tokens=10,
                    )
                )
                await s.commit()
    finally:
        await engine.dispose()
