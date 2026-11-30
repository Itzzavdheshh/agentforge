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

