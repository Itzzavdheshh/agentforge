"""Unit tests for M2 structured JSON logging, PostgreSQL dialect locks, and circuit breaker."""

from __future__ import annotations

import io
import json
import logging

import pytest
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql
from uvicorn.logging import AccessFormatter

from agentforge.config import (
    JsonLogFormatter,
    Settings,
    configure_logging,
    correlation_id_var,
)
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


def test_uvicorn_access_formatter_preserves_args_redacts_urls_and_handles_multiple_handlers() -> (
    None
):
    access_logger = logging.getLogger("uvicorn.access")
    app_logger = logging.getLogger("agentforge.m2_access_test")
    old_access_handlers = list(access_logger.handlers)
    old_access_propagate = access_logger.propagate
    old_access_level = access_logger.level

    old_access_filters = list(access_logger.filters)
    app_parent = logging.getLogger("agentforge")
    old_app_handlers = list(app_parent.handlers)
    old_app_level = app_parent.level

    std_stream = io.StringIO()
    json_stream = io.StringIO()
    access_handler = logging.StreamHandler(std_stream)
    access_handler.setFormatter(
        AccessFormatter(
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
            use_colors=False,
        )
    )
    extra_json_handler = logging.StreamHandler(json_stream)
    extra_json_handler.setFormatter(JsonLogFormatter())

    access_logger.handlers = [access_handler, extra_json_handler]
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False

    app_stream = io.StringIO()
    app_handler = logging.StreamHandler(app_stream)
    app_parent.addHandler(app_handler)
    app_parent.setLevel(logging.INFO)

    try:
        settings = Settings(
            json_logging=False,
            gemini_api_key=SecretStr("AIzaSyAccessTestSecretKey1234567890"),
            operator_admin_token=SecretStr("op-custom-admin-secret-999"),
        )
        configure_logging(settings)

        # Standard Uvicorn 5-tuple access record with secrets and percent-encoding in URL query.
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:51234",
            "GET",
            "/health?q=100%25&key=AIzaSyAccessTestSecretKey1234567890&tok=op-custom-admin-secret-999",
            "1.1",
            200,
        )
        # Ordinary application log continues redacting formatted arguments cleanly.
        app_logger.info("Ordinary log token=%s", "op-custom-admin-secret-999")

        std_out = std_stream.getvalue().strip()
        assert "127.0.0.1:51234" in std_out
        assert "GET /health?q=100%25&key=" in std_out
        assert "200" in std_out
        assert "AIzaSyAccessTestSecretKey" not in std_out
        assert "op-custom-admin-secret-999" not in std_out
        assert "[REDACTED" in std_out

        parsed_json = json.loads(json_stream.getvalue().strip())
        assert "127.0.0.1:51234" in parsed_json["message"]
        assert "AIzaSyAccessTestSecretKey" not in parsed_json["message"]
        assert "op-custom-admin-secret-999" not in parsed_json["message"]

        app_out = app_stream.getvalue().strip()
        assert "op-custom-admin-secret-999" not in app_out
        assert "[REDACTED_SECRET]" in app_out
    finally:
        access_logger.handlers = old_access_handlers
        access_logger.filters = old_access_filters
        access_logger.propagate = old_access_propagate
        access_logger.setLevel(old_access_level)
        app_parent.handlers = old_app_handlers
        app_parent.setLevel(old_app_level)


def test_uvicorn_access_json_logging_redacts_url_secrets() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    old_handlers = list(access_logger.handlers)
    old_propagate = access_logger.propagate
    old_level = access_logger.level

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    access_logger.handlers = [handler]
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False
    try:
        settings = Settings(
            json_logging=True,
            gemini_api_key=SecretStr("AIzaSyJsonAccessSecret1234567890123"),
        )
        configure_logging(settings)
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "10.0.0.5:443",
            "GET",
            "/ready?api_key=AIzaSyJsonAccessSecret1234567890123",
            "1.1",
            200,
        )
        parsed = json.loads(stream.getvalue().strip())
        assert parsed["logger"] == "uvicorn.access"
        assert "AIzaSyJsonAccessSecret" not in parsed["message"]
        assert "[REDACTED" in parsed["message"]
        assert "200" in parsed["message"]
    finally:
        access_logger.handlers = old_handlers
        access_logger.propagate = old_propagate
        access_logger.setLevel(old_level)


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
