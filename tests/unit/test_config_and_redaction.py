"""Unit tests for Milestone 1 configuration, secret redaction, and Host/Origin checks."""

from __future__ import annotations

import io
import logging
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from agentforge.config import Settings, configure_logging, redact_secrets
from agentforge.http_security import StrictHostOriginMiddleware, is_host_allowed, is_origin_allowed


def test_settings_start_cleanly_without_api_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTFORGE_GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("AGENTFORGE_TAVILY_API_KEY", raising=False)
    settings = Settings()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.gemini_api_key is None
    assert settings.tavily_api_key is None
    assert settings.enable_dns_rebinding_protection is True
    assert settings.active_secrets() == []


def test_redact_secrets_masks_known_and_explicit_credentials() -> None:
    sample = (
        "google=AIzaSyDummyGoogleKeyValue1234567890 "
        "openai=sk-proj-DummySecretValue1234567890 "
        "tavily=tvly-DummyKeyValue12345 "
        "groq=gsk_DummyGroqSecret1234567890 "
        "hf=hf_DummyHuggingFaceToken123456 "
        "auth='Bearer supersecrettokenvalue12345' "
        "db=postgresql+asyncpg://agentforge_test_role:SecretPgPass99@"
        "127.0.0.1:5432/agentforge_m8a_test "
        "custom=very-custom-secret-value"
    )
    masked = redact_secrets(sample, extra_secrets=["very-custom-secret-value"])
    assert "AIzaSyDummy" not in masked
    assert "sk-proj-Dummy" not in masked
    assert "tvly-Dummy" not in masked
    assert "gsk_Dummy" not in masked
    assert "hf_Dummy" not in masked
    assert "supersecrettokenvalue12345" not in masked
    assert "SecretPgPass99" not in masked
    assert "[REDACTED_PASSWORD]" in masked
    assert "very-custom-secret-value" not in masked


def test_logging_filter_redacts_percent_formatted_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        settings = Settings(
            gemini_api_key=SecretStr("AIzaSyFakeSecretArgForLogging987654"),
        )
        configure_logging(settings)
        test_logger = logging.getLogger("agentforge.test_redaction")
        test_logger.info(
            "Using key %s and token Bearer %s",
            "AIzaSyFakeSecretArgForLogging987654",
            "tok_abcdef123456",
        )
        output = stream.getvalue()
        assert "AIzaSyFakeSecretArgForLogging987654" not in output
        assert "tok_abcdef123456" not in output
        assert "[REDACTED" in output
    finally:
        root.removeHandler(handler)


def test_strict_host_validation_rejects_spoofed_suffixes() -> None:
    allowed = ["127.0.0.1:*", "localhost:*", "127.0.0.1", "localhost"]
    assert is_host_allowed("127.0.0.1:8000", allowed) is True
    assert is_host_allowed("localhost:5173", allowed) is True
    assert is_host_allowed("127.0.0.1", allowed) is True
    assert is_host_allowed("evil.example.com", allowed) is False
    assert is_host_allowed("127.0.0.1:8000.evil.com", allowed) is False
    assert is_host_allowed("localhost:notaport", allowed) is False
    assert is_host_allowed("", allowed) is False
    assert is_host_allowed(None, allowed) is False


def test_strict_origin_validation_rejects_untrusted_and_spoofed_origins() -> None:
    allowed = ["http://127.0.0.1:*", "http://localhost:*", "http://127.0.0.1", "http://localhost"]
    assert is_origin_allowed(None, allowed) is True
    assert is_origin_allowed("http://localhost:3000", allowed) is True
    assert is_origin_allowed("http://127.0.0.1:8000", allowed) is True
    assert is_origin_allowed("https://evil.example.com", allowed) is False
    assert is_origin_allowed("http://localhost:8000.evil.com", allowed) is False
    assert is_origin_allowed("https://localhost:3000", allowed) is False
    assert is_origin_allowed("null", allowed) is False


async def test_strict_middleware_rejects_duplicate_host_headers() -> None:
    called = False

    async def dummy_app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal called
        called = True

    middleware = StrictHostOriginMiddleware(
        dummy_app,
        allowed_hosts=["127.0.0.1:*"],
        allowed_origins=["http://127.0.0.1:*"],
        enabled=True,
    )
    sent_messages: list[MutableMapping[str, Any]] = []

    async def receive() -> MutableMapping[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent_messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [
            (b"host", b"127.0.0.1:8000"),
            (b"host", b"evil.example.com"),
        ],
    }
    await middleware(scope, receive, send)
    assert called is False
    assert sent_messages[0]["status"] == 421

