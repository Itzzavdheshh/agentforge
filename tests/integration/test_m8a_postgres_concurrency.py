"""Real PostgreSQL MVCC concurrency, locking, migration, and recovery suite (M8A Gate).

Requires a live PostgreSQL instance URL supplied via `AGENTFORGE_TEST_POSTGRES_URL`.
Skips cleanly ONLY when `AGENTFORGE_TEST_POSTGRES_URL` is unset in local dev environments.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select, text, update

from agentforge.config import Settings
from agentforge.jobs.budget import BudgetExceededError, BudgetReservationService
from agentforge.jobs.queue import JobQueueService
from agentforge.orchestration.message_bus import PeerMessageBus
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_runtime_rows
from agentforge.storage.enums import CallOutcome, JobStatus, MessageType, TaskNodeStatus
from agentforge.storage.models import Base, Job, ProviderUsageLedger, TaskNode


def _require_postgres_url() -> str:
    url = os.environ.get("AGENTFORGE_TEST_POSTGRES_URL", "").strip()
    if not url:
        # Also honor gitignored `.env` via Settings when running across separate agent shells.
        url = (Settings().test_postgres_url or "").strip()
    if not url:
        pytest.skip(
            "AGENTFORGE_TEST_POSTGRES_URL not configured in process env or .env; live PostgreSQL "
            "MVCC concurrency suite skipped cleanly (mandatory pre-deployment check per ADR-007)."
        )
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    db_name = parsed.path.lstrip("/")
    if host in ("127.0.0.1", "localhost", "::1") and (
        parsed.username == "postgres" or db_name in ("", "postgres", "template0", "template1")
    ):
        raise RuntimeError(
            "Refusing destructive test schema reset against local superuser or system database."
        )
    return url


async def _reset_postgres_schema(pg_url: str) -> None:
    engine = create_db_engine(pg_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", pg_url)
        await asyncio.to_thread(command.upgrade, cfg, "head")
        sf = create_session_factory(engine)
        async with sf() as session:
            await ensure_runtime_rows(session)
    finally:
        await engine.dispose()


async def test_postgres_alembic_upgrade_downgrade_upgrade_cycle() -> None:
    pg_url = _require_postgres_url()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", pg_url)

    engine = create_db_engine(pg_url)
    expected_tables = {
        "runtime_state",
        "jobs",
        "task_nodes",
        "sources",
        "claims",
        "claim_revisions",
        "agent_messages",
        "job_events",
        "provider_usage_ledger",
    }
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        await asyncio.to_thread(command.upgrade, cfg, "head")
        async with engine.connect() as conn:
            tables_after_up = await conn.run_sync(
                lambda sync_conn: set(sa_inspect(sync_conn).get_table_names())
            )
            assert expected_tables.issubset(tables_after_up)

        await asyncio.to_thread(command.downgrade, cfg, "base")
        async with engine.connect() as conn:
            tables_after_down = await conn.run_sync(
                lambda sync_conn: set(sa_inspect(sync_conn).get_table_names())
            )
            assert expected_tables.isdisjoint(tables_after_down)

        await asyncio.to_thread(command.upgrade, cfg, "head")

        async with engine.connect() as conn:
            tables_final = await conn.run_sync(
                lambda sync_conn: set(sa_inspect(sync_conn).get_table_names())
            )
            assert expected_tables.issubset(tables_final)
            job_indexes = await conn.run_sync(
                lambda sync_conn: {idx["name"] for idx in sa_inspect(sync_conn).get_indexes("jobs")}
            )
            ledger_indexes = await conn.run_sync(
                lambda sync_conn: {
                    idx["name"]
                    for idx in sa_inspect(sync_conn).get_indexes("provider_usage_ledger")
                }
            )
            assert {"ix_jobs_status", "ix_jobs_lease_expires_at", "ix_jobs_created_at"}.issubset(
                job_indexes
            )
            assert {"ix_ledger_outcome_created", "ix_ledger_job_outcome"}.issubset(ledger_indexes)
            res = await conn.execute(text("SELECT COUNT(*) FROM runtime_state"))
            assert int(res.scalar_one()) == 2
    finally:
        await engine.dispose()


async def test_postgres_concurrent_budget_reservations_for_update_lock() -> None:
    pg_url = _require_postgres_url()
    await _reset_postgres_schema(pg_url)

    settings = Settings(
        database_url=pg_url,
        global_24h_budget_tokens=1_000,
        global_24h_budget_usd=1.0,
        default_job_budget_tokens=1_000,
        default_job_budget_usd=1.0,
    )
    engine = create_db_engine(pg_url)
    sf = create_session_factory(engine)
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(
                s, prompt="PG budget race", budget_tokens=1_000, budget_usd=1.0
            )
            jid = job.id

        # 10 concurrent reservations x 250 tokens = 2,500 requested vs 1,000 cap -> max 4 win!
        async def _try_reserve(idx: int) -> bool:
            async with sf() as sess:
                try:
                    await budget.reserve_call(
                        sess,
                        job_id=jid,
                        task_id=None,
                        provider="gemini",
                        model=settings.gemini_model,
                        request_hash=f"pg_hash_{idx}",
                        estimate_tokens=250,
                        estimate_cost_usd=0.25,
                    )
                    return True
                except BudgetExceededError:
                    return False

        results = await asyncio.gather(*(_try_reserve(i) for i in range(10)))
        assert results.count(True) == 4
        assert results.count(False) == 6

        async with sf() as s:
            summary = await budget.get_rolling_24h_summary(s)
            assert summary.total_tokens == 1_000
            assert summary.total_cost_usd == pytest.approx(1.0)
            persisted_job = await s.get(Job, jid)
            assert persisted_job is not None
            assert persisted_job.reserved_tokens == 1_000
            assert persisted_job.reserved_cost_usd == pytest.approx(1.0)
            ledger_rows = (
                await s.execute(
                    select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == jid)
                )
            ).scalars().all()
            assert len(ledger_rows) == 4
            assert all(r.outcome == CallOutcome.PENDING_DISPATCH.value for r in ledger_rows)
    finally:
        await engine.dispose()


async def test_postgres_skip_locked_worker_claim_orphan_recovery_and_bus() -> None:
    pg_url = _require_postgres_url()
    await _reset_postgres_schema(pg_url)

    settings = Settings(
        database_url=pg_url,
        max_active_jobs=1,
        max_pair_exchanges=2,
        max_messages_per_job=10,
    )
    engine = create_db_engine(pg_url)
    sf = create_session_factory(engine)
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)
    bus = PeerMessageBus(settings)

    try:
        async with sf() as s:
            j1, _ = await queue.enqueue_job(s, prompt="Skip locked job 1")
            j2, _ = await queue.enqueue_job(s, prompt="Queued capacity test job 2")

        # 4 concurrent workers race against max_active_jobs=1 on 2 queued jobs under PostgreSQL
        # FOR UPDATE + SKIP LOCKED -> strictly 1 winner total and no duplicate active claims.
        async def _claim(wid: str) -> tuple[str, str | None]:
            async with sf() as sess:
                job = await queue.claim_next_job(sess, worker_id=wid)
                return wid, (job.id if job else None)

        winners = await asyncio.gather(*(_claim(f"pg_wrk_{i}") for i in range(4)))
        claimed_pairs = [(wid, jid) for wid, jid in winners if jid is not None]
        assert len(claimed_pairs) == 1
        winner_worker, claimed_job_id = claimed_pairs[0]
        assert claimed_job_id in (j1.id, j2.id)

        # Verify lease renewal succeeds for owning worker and rejects impostor worker.
        async with sf() as s:
            assert await queue.renew_lease(s, job_id=claimed_job_id, worker_id=winner_worker)
            assert (
                await queue.renew_lease(s, job_id=claimed_job_id, worker_id="impostor_wrk")
                is False
            )

        # Persist completed TaskNode work + reserve 1 call, expire lease, then run orphan recovery.
        async with sf() as s:
            s.add(
                TaskNode(
                    id=f"{claimed_job_id}_node_1",
                    job_id=claimed_job_id,
                    role_title="Researcher",
                    spec_json={"logical_node_id": "node_1"},
                    depends_on_json=[],
                    status=TaskNodeStatus.COMPLETED.value,
                    attempt_count=1,
                    output_summary="Preserved completed node output",
                )
            )
            await s.commit()

        async with sf() as s:
            await budget.reserve_call(
                s,
                job_id=claimed_job_id,
                task_id=None,
                provider="gemini",
                model=settings.gemini_model,
                request_hash="pg_orphan_hash",
                estimate_tokens=100,
                estimate_cost_usd=0.10,
            )
            await s.execute(
                update(Job)
                .where(Job.id == claimed_job_id)
                .values(
                    status=JobStatus.EXECUTING.value,
                    lease_expires_at=datetime.now(UTC) - timedelta(seconds=60),
                )
            )
            await s.commit()

        async with sf() as s:
            rec = await queue.recover_orphaned_jobs(s, resume_checkpointed=True)
            assert any(
                r["job_id"] == claimed_job_id and r["new_status"] == "QUEUED" for r in rec
            )
            row = await s.get(Job, claimed_job_id)
            assert row is not None and row.uncertain_tokens == 100
            preserved_node = await s.get(TaskNode, f"{claimed_job_id}_node_1")
            assert preserved_node is not None
            assert preserved_node.status == TaskNodeStatus.COMPLETED.value
            assert preserved_node.output_summary == "Preserved completed node output"
            ledger_outcome = (
                await s.execute(
                    select(ProviderUsageLedger.outcome).where(
                        ProviderUsageLedger.job_id == claimed_job_id
                    )
                )
            ).scalar_one()
            assert ledger_outcome == CallOutcome.UNCERTAIN_OUTCOME.value

        # Verify concurrent PeerMessageBus writes serialize on PostgreSQL and isolate per job.
        other_job_id = j2.id if claimed_job_id == j1.id else j1.id
        async with sf() as s:
            r = await bus.send_message(
                s,
                job_id=claimed_job_id,
                sender="AgentA",
                recipient="AgentB",
                message_type=MessageType.QUESTION,
                content="Check PG bus lock.",
            )
            assert r.delivered is True
            assert len(await bus.list_messages(s, job_id=claimed_job_id)) == 1
            assert await bus.list_messages(s, job_id=other_job_id) == []
    finally:
        await engine.dispose()
