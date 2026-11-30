"""Integration tests for M2 crash recovery, Gemini retry/billing rules, and operator controls."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from google.genai import errors as genai_errors
from pydantic import BaseModel, SecretStr
from sqlalchemy import select, update

from agentforge.config import Settings
from agentforge.jobs.budget import BudgetReservationService, EmergencyStopError
from agentforge.jobs.queue import JobQueueService, QueueFullError
from agentforge.jobs.worker import DurableWorker
from agentforge.llm.base import LLMRequest, PreDispatchLocalError, ProviderCallError
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.main import create_app
from agentforge.security.operator import (
    OperatorAuthError,
    is_emergency_stop_active,
    set_emergency_stop,
)
from agentforge.storage.db import (
    create_db_engine,
    create_session_factory,
    ensure_schema_and_seed,
)
from agentforge.storage.enums import CallOutcome, FailureCategory, JobStatus
from agentforge.storage.models import Job, JobEvent, ProviderUsageLedger, TaskNode


class _StructuredAnswer(BaseModel):
    conclusion: str
    confidence: int


class _FakeHeaders(dict[str, str]):
    pass


class _FakeResponse:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = _FakeHeaders(headers)


class _SimulatedProcessCrash(BaseException):
    """Distinct non-Exception crash simulating sudden worker termination mid-commit."""


async def test_worker_crash_matrix_and_post_response_uncertain_recovery(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'crash_matrix.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        worker_lease_seconds=10,
        worker_heartbeat_seconds=1.0,
        max_job_recovery_attempts=2,
        global_24h_budget_tokens=10_000,
    )
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)

    try:
        # Case A: Crash while QUEUED -> restarting worker executes job.
        async with sf() as s:
            q_job, _ = await queue.enqueue_job(s, prompt="Queued crash test")

        async def _ok_handler(_s: Any, job: Job) -> str:
            return f"answered:{job.prompt}"

        w1 = DurableWorker(
            worker_id="wrk_1", session_factory=sf, settings=settings, handler=_ok_handler
        )
        processed = await w1.process_one_job()
        assert processed == q_job.id
        async with sf() as s:
            refreshed = await s.get(Job, q_job.id)
            assert refreshed is not None
            assert refreshed.status == JobStatus.COMPLETED.value
            assert refreshed.final_answer == "answered:Queued crash test"

        # Case B: Simultaneous two-worker claim race -> strictly 1 winner.
        async with sf() as s:
            race_job, _ = await queue.enqueue_job(s, prompt="Race test")

        async def _race_claim(wid: str) -> str | None:
            async with sf() as s:
                claimed = await queue.claim_next_job(s, worker_id=wid)
                return claimed.id if claimed else None

        winners = await asyncio.gather(_race_claim("race_a"), _race_claim("race_b"))
        assert winners.count(race_job.id) == 1
        assert winners.count(None) == 1

        # Case C: Crash while CLAIMED (expired lease) -> orphan recovery requeues cleanly.
        async with sf() as s:
            past = datetime.now(UTC) - timedelta(seconds=60)
            await s.execute(
                update(Job).where(Job.id == race_job.id).values(lease_expires_at=past)
            )
            await s.commit()
        async with sf() as s:
            rec_events = await queue.recover_orphaned_jobs(s)
            assert any(
                e["job_id"] == race_job.id and e["new_status"] == "QUEUED" for e in rec_events
            )

        # Consume race_job so queue is clear.
        assert await w1.process_one_job() == race_job.id

        # Case D: Crash between external HTTP 200 provider response and DB commit!
        async with sf() as s:
            mid_job, _ = await queue.enqueue_job(s, prompt="Mid-dispatch crash", budget_tokens=500)
            await queue.claim_next_job(s, worker_id="wrk_crash")
            await queue.update_job_stage(
                s, job_id=mid_job.id, worker_id="wrk_crash", status=JobStatus.EXECUTING
            )
            # Mark one completed TaskNode to ensure recovery preserves completed work.
            s.add(
                TaskNode(
                    id="node_done_1",
                    job_id=mid_job.id,
                    role_title="Researcher",
                    spec_json={"role": "Researcher"},
                    depends_on_json=[],
                    status="COMPLETED",
                    output_summary="Saved specialist finding",
                )
            )
            await s.commit()

        provider_calls = 0

        async def _ok_invoke(
            _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
        ) -> RawProviderReply:
            nonlocal provider_calls
            provider_calls += 1
            return RawProviderReply(
                text="Gemini generated answer",
                prompt_tokens=20,
                completion_tokens=30,
                total_tokens=50,
            )

        async def _crash_before_commit(_call_id: str, _reply: RawProviderReply) -> None:
            raise _SimulatedProcessCrash("Simulated process kill after HTTP 200 before DB commit")

        crashing_provider = GeminiProvider(
            settings,
            budget_service=budget,
            invoker=_ok_invoke,
            after_response_hook=_crash_before_commit,
        )

        with pytest.raises(_SimulatedProcessCrash):
            async with sf() as s:
                await crashing_provider.complete_text(
                    s,
                    job_id=mid_job.id,
                    task_id="node_exec_2",
                    request=LLMRequest(prompt="Verify claim", max_output_tokens=100),
                )

        # Provider was invoked once; ledger remains in PENDING_DISPATCH before orphan sweep.
        assert provider_calls == 1

        # Simulate expired lease and run orphan recovery sweep.
        async with sf() as s:
            await s.execute(
                update(Job)
                .where(Job.id == mid_job.id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=30))
            )
            await s.commit()

        async with sf() as s:
            recovered = await queue.recover_orphaned_jobs(s)
            assert any(r["job_id"] == mid_job.id for r in recovered)

            mid_row = await s.get(Job, mid_job.id)
            assert mid_row is not None
            assert mid_row.status == JobStatus.INTERRUPTED.value
            assert mid_row.reserved_tokens == 0
            assert mid_row.uncertain_tokens > 0
            assert mid_row.uncertain_cost_usd > 0.0
            assert mid_row.missing_gaps_json is not None

            ledger_rows = (
                await s.execute(
                    select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == mid_job.id)
                )
            ).scalars().all()
            assert len(ledger_rows) == 1
            assert ledger_rows[0].outcome == CallOutcome.UNCERTAIN_OUTCOME.value
            assert ledger_rows[0].reserved_tokens == 0
            assert ledger_rows[0].uncertain_tokens > 0
            assert ledger_rows[0].error_category == FailureCategory.WORKER_CRASH_UNCERTAIN.value

            # Completed specialist node preserved and zero extra provider calls made.
            preserved_node = await s.get(TaskNode, "node_done_1")
            assert preserved_node is not None and preserved_node.status == "COMPLETED"
            assert provider_calls == 1

            events = (
                await s.execute(select(JobEvent).where(JobEvent.job_id == mid_job.id))
            ).scalars().all()
            assert any(ev.event_type == "ORPHAN_RECOVERY_INTERRUPTED" for ev in events)
    finally:
        await engine.dispose()


async def test_conservative_gemini_retry_and_billing_classification(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'retry_policy.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        gemini_max_retries=2,
        gemini_retry_base_delay_seconds=0.01,
        global_24h_budget_tokens=10_000,
    )
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)
    sleeps: list[float] = []

    async def _fast_sleep(delay: float) -> None:
        sleeps.append(delay)

    try:
        # 1. Pre-connect failure + verified-unbilled 429 retry then succeed structured output.
        attempts = 0

        async def _flaky_then_ok(
            _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
        ) -> RawProviderReply:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ConnectError("DNS/connect failed before socket open")
            if attempts == 2:
                raise genai_errors.APIError(
                    429,
                    {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
                    _FakeResponse({"Retry-After": "0.02"}),
                )
            return RawProviderReply(
                text='{"conclusion": "Verified result", "confidence": 9}',
                prompt_tokens=15,
                completion_tokens=10,
                total_tokens=25,
            )

        provider = GeminiProvider(
            settings,
            budget_service=budget,
            invoker=_flaky_then_ok,
            sleep_fn=_fast_sleep,
        )
        async with sf() as s:
            j1, _ = await queue.enqueue_job(s, prompt="Structured retry test")
            resp = await provider.complete_structured(
                s,
                job_id=j1.id,
                task_id=None,
                request=LLMRequest(prompt="Test", max_output_tokens=100),
                response_schema=_StructuredAnswer,
            )
            assert attempts == 3
            assert resp.parsed is not None
            assert resp.parsed.conclusion == "Verified result"
            assert resp.total_tokens == 25
            assert sleeps[1] == pytest.approx(0.02)

            rows = (
                await s.execute(
                    select(ProviderUsageLedger)
                    .where(ProviderUsageLedger.job_id == j1.id)
                    .order_by(ProviderUsageLedger.created_at.asc())
                )
            ).scalars().all()
            assert [r.outcome for r in rows] == [
                CallOutcome.PRE_DISPATCH_FAILURE.value,
                CallOutcome.RATE_LIMITED.value,
                CallOutcome.SUCCEEDED.value,
            ]
            assert rows[0].reserved_tokens == 0 and rows[0].actual_tokens == 0
            assert rows[1].reserved_tokens == 0 and rows[1].actual_tokens == 0
            assert rows[2].actual_tokens == 25 and rows[2].actual_cost_usd > 0.0

        # 2. Ambiguous 502 / TimeoutError / RemoteProtocolError NEVER auto-retry & mark UNCERTAIN.
        for label, exc_to_raise, expected_outcome in [
            (
                "ambiguous_502",
                genai_errors.APIError(502, {"error": {"message": "Bad gateway"}}),
                CallOutcome.UNCERTAIN_OUTCOME,
            ),
            ("read_timeout", TimeoutError("read timed out"), CallOutcome.TIMEOUT_UNCERTAIN),
            (
                "midflight_reset",
                httpx.RemoteProtocolError("connection reset after write"),
                CallOutcome.UNCERTAIN_OUTCOME,
            ),
        ]:
            call_count = 0

            async def _always_fail(
                _req: LLMRequest,
                _model: str,
                _schema: type[BaseModel] | None,
                exc: BaseException = exc_to_raise,
            ) -> RawProviderReply:
                nonlocal call_count
                call_count += 1
                raise exc

            uncertain_provider = GeminiProvider(
                settings,
                budget_service=budget,
                invoker=_always_fail,
                sleep_fn=_fast_sleep,
            )
            async with sf() as s:
                j_unc, _ = await queue.enqueue_job(s, prompt=label)
                with pytest.raises(ProviderCallError) as exc_info:
                    await uncertain_provider.complete_text(
                        s,
                        job_id=j_unc.id,
                        task_id=None,
                        request=LLMRequest(prompt="test", max_output_tokens=100),
                    )
                assert exc_info.value.outcome == expected_outcome
                assert exc_info.value.retryable is False
                assert call_count == 1
                job_check = await s.get(Job, j_unc.id)
                assert job_check is not None
                assert job_check.uncertain_tokens > 0
                assert job_check.uncertain_cost_usd > 0.0

        # 3. PreDispatchLocalError and confirmed 400 never retry and release budget (0 uncertain).
        local_calls = 0

        async def _raise_400(
            _req: LLMRequest, _model: str, _schema: type[BaseModel] | None
        ) -> RawProviderReply:
            nonlocal local_calls
            local_calls += 1
            raise genai_errors.APIError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}})

        p400 = GeminiProvider(settings, budget_service=budget, invoker=_raise_400)
        async with sf() as s:
            j400, _ = await queue.enqueue_job(s, prompt="400 check")
            with pytest.raises(ProviderCallError) as err400:
                await p400.complete_text(
                    s,
                    job_id=j400.id,
                    task_id=None,
                    request=LLMRequest(prompt="bad payload", max_output_tokens=50),
                )
            assert local_calls == 1
            assert err400.value.outcome == CallOutcome.CONFIRMED_PROVIDER_FAILURE
            j400_db = await s.get(Job, j400.id)
            assert j400_db is not None
            assert j400_db.reserved_tokens == 0
            assert j400_db.uncertain_tokens == 0
    finally:
        await engine.dispose()


def test_gemini_client_disables_sdk_hidden_retries(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'sdk.db').as_posix()}",
        gemini_api_key=SecretStr("AIzaSyFakeKeyForClientInitOnly123456"),
        gemini_timeout_seconds=12.5,
    )
    provider = GeminiProvider(settings)
    client = provider._get_client()
    http_opts = client._api_client._http_options
    assert http_opts.timeout == 12500
    assert http_opts.retry_options is not None
    assert http_opts.retry_options.attempts == 1

    # Missing key raises PreDispatchLocalError cleanly.
    no_key_provider = GeminiProvider(Settings(gemini_api_key=None))
    with pytest.raises(PreDispatchLocalError):
        no_key_provider._get_client()


async def test_queue_cap_and_operator_only_emergency_stop_isolation(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'op_stop.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_queued_jobs=2,
        operator_admin_token=SecretStr("op-secret-token-xyz"),
    )
    queue = JobQueueService(settings)
    budget = BudgetReservationService(settings)

    try:
        async with sf() as s:
            j1, _ = await queue.enqueue_job(s, prompt="First")
            j1_id = j1.id
            await queue.enqueue_job(s, prompt="Second")
            with pytest.raises(QueueFullError):
                await queue.enqueue_job(s, prompt="Third overflows")

            # Wrong operator token cannot change EMERGENCY_STOP.
            with pytest.raises(OperatorAuthError):
                await set_emergency_stop(
                    s,
                    enabled=True,
                    operator_id="attacker",
                    reason="unauthorized",
                    settings=settings,
                    provided_token="wrong-token",
                )

        async with sf() as s:
            assert await is_emergency_stop_active(s, settings) is False

        # Valid operator token activates EMERGENCY_STOP (fresh session after read).
        async with sf() as s:
            await set_emergency_stop(
                s,
                enabled=True,
                operator_id="ops-lead",
                reason="quota_protection",
                settings=settings,
                provided_token="op-secret-token-xyz",
            )

        async with sf() as s:
            assert await is_emergency_stop_active(s, settings) is True

        # New expensive jobs and provider reservations are blocked cleanly.
        async with sf() as s:
            with pytest.raises(EmergencyStopError):
                await queue.enqueue_job(s, prompt="Blocked while stopped")
        async with sf() as s:
            with pytest.raises(EmergencyStopError):
                await budget.reserve_call(
                    s,
                    job_id=j1_id,
                    task_id=None,
                    provider="gemini",
                    model="gemini-2.5-flash",
                    request_hash="blocked",
                    estimate_tokens=50,
                    estimate_cost_usd=0.001,
                )

            # Read-only lookup still works cleanly while EMERGENCY_STOP is active.
            existing = await s.get(Job, j1_id)
            assert existing is not None and existing.prompt == "First"
    finally:
        await engine.dispose()

    # Verify public HTTP / MCP routes provide zero mutation control over emergency_stop.
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8000"
    ) as client:
        ready = await client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["emergency_stop"] is True
        assert ready.json()["status"] == "degraded"
        # No mutation endpoints exist publicly (FastAPI falls through mount -> 404 or 405).
        assert (await client.post("/ready")).status_code in (404, 405)
        assert (await client.post("/emergency_stop")).status_code == 404
        assert (await client.post("/mcp/emergency_stop")).status_code == 404


async def test_live_gemini_smoke_if_configured(tmp_path: Path) -> None:
    live_settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live_gemini.db').as_posix()}"
    )
    if live_settings.gemini_api_key is None or not live_settings.gemini_api_key.get_secret_value():
        pytest.skip("AGENTFORGE_GEMINI_API_KEY not configured locally; live Gemini test skipped.")

    engine = create_db_engine(live_settings.database_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(live_settings)
    provider = GeminiProvider(live_settings)
    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Live smoke check")
            res = await provider.complete_structured(
                s,
                job_id=job.id,
                task_id=None,
                request=LLMRequest(
                    prompt="Return conclusion='ok' and confidence=10.",
                    max_output_tokens=64,
                ),
                response_schema=_StructuredAnswer,
            )
            assert res.parsed is not None
            assert res.total_tokens > 0
    finally:
        await engine.dispose()
