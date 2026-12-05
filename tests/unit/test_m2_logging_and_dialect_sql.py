"""Unit tests for M2 structured JSON logging, PostgreSQL dialect locks, and circuit breaker."""

from __future__ import annotations

import io
import json
import logging

import pytest
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from agentforge.config import Settings, configure_logging, correlation_id_var
from agentforge.jobs.budget import build_global_lock_query, build_job_lock_query
from agentforge.jobs.queue import build_claim_candidate_query, build_claim_capacity_lock_query
from agentforge.security.circuit_breaker import CircuitOpenError, ProviderCircuitBreaker


def test_json_logging_includes_correlation_id_and_redacts_secrets() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    for h in old_handlers:
        root.removeHandler(h)
    root.addHandler(handler)

    token = correlation_id_var.set("corr-test-123")
    try:
        settings = Settings(
            json_logging=True,
            gemini_api_key=SecretStr("AIzaSySuperSecretKeyValue1234567890"),
        )
        configure_logging(settings)
        test_logger = logging.getLogger("agentforge.m2_json_test")
        test_logger.info("Dispatching with key %s", "AIzaSySuperSecretKeyValue1234567890")
        rendered = stream.getvalue().strip()
        parsed = json.loads(rendered)
        assert parsed["correlation_id"] == "corr-test-123"
        assert "AIzaSySuperSecretKeyValue" not in parsed["message"]
        assert "[REDACTED" in parsed["message"]
    finally:
        correlation_id_var.reset(token)
        root.removeHandler(handler)
        for h in old_handlers:
            root.addHandler(h)


def test_postgresql_dialect_emits_for_update_and_skip_locked_sql() -> None:
    pg_dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    global_sql = str(
        build_global_lock_query(use_for_update=True).compile(dialect=pg_dialect)
    )
    job_sql = str(
        build_job_lock_query("job_123", use_for_update=True).compile(dialect=pg_dialect)
    )
    claim_cap_sql = str(
        build_claim_capacity_lock_query(use_for_update=True).compile(dialect=pg_dialect)
    )
    claim_sql = str(
        build_claim_candidate_query(use_skip_locked=True).compile(dialect=pg_dialect)
    )

    assert "FOR UPDATE" in global_sql
    assert "runtime_state" in global_sql
    assert "FOR UPDATE" in job_sql
    assert "jobs" in job_sql
    assert "FOR UPDATE" in claim_cap_sql
    assert "runtime_state" in claim_cap_sql
    assert "FOR UPDATE SKIP LOCKED" in claim_sql


async def test_circuit_breaker_opens_and_recovers_after_cooldown() -> None:
    now = 100.0

    def fake_clock() -> float:
        return now

    breaker = ProviderCircuitBreaker(
        failure_threshold=2, cooldown_seconds=15.0, clock=fake_clock
    )
    await breaker.check_allowed()
    assert await breaker.record_failure() is False
    assert await breaker.record_failure() is True
    assert breaker.is_open is True

    with pytest.raises(CircuitOpenError):
        await breaker.check_allowed()

    now += 16.0
    await breaker.check_allowed()
    await breaker.record_success()
    assert breaker.consecutive_failures == 0
    assert breaker.is_open is False
