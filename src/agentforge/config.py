"""Application configuration and secret-redacting logging utilities."""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME = "AgentForge"
APP_VERSION = "0.1.0"
MILESTONE_ID = "M1"

correlation_id_var: ContextVar[str | None] = ContextVar("agentforge_correlation_id", default=None)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "[REDACTED_SK_KEY]"),
    (re.compile(r"tvly-[A-Za-z0-9_-]{12,}"), "[REDACTED_TAVILY_KEY]"),
    (re.compile(r"gsk_[A-Za-z0-9_-]{16,}"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"hf_[A-Za-z0-9]{16,}"), "[REDACTED_HF_TOKEN]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{12,}=*"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(r"(?i)([a-z][a-z0-9+.-]*://[^:/\s@]+:)[^@\s]+(@)"),
        r"\1[REDACTED_PASSWORD]\2",
    ),
    (
        re.compile(
            r"(?i)((?:api[_-]?key|access[_-]?token|secret|password|operator[_-]?token)"
            r"\s*[=:]\s*)[^\s,;'\"]+"
        ),
        r"\1[REDACTED]",
    ),
)


class Settings(BaseSettings):
    """Runtime settings loaded from environment / `.env`."""

    model_config = SettingsConfigDict(
        env_prefix="AGENTFORGE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["development", "test", "production"] = "development"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    json_logging: bool = False

    enable_dns_rebinding_protection: bool = True
    allowed_hosts: list[str] = Field(
        default_factory=lambda: [
            "127.0.0.1:*",
            "localhost:*",
            "[::1]:*",
            "127.0.0.1",
            "localhost",
            "[::1]",
        ]
    )
    allowed_origins: list[str] = Field(
        default_factory=lambda: [
            "http://127.0.0.1:*",
            "http://localhost:*",
            "http://[::1]:*",
            "http://127.0.0.1",
            "http://localhost",
            "http://[::1]",
        ]
    )
    max_request_body_bytes: int = Field(default=65536, ge=1024, le=4 * 1024 * 1024)


    gemini_api_key: SecretStr | None = None
    tavily_api_key: SecretStr | None = None
    operator_admin_token: SecretStr | None = None

    def active_secrets(self) -> list[str]:
        """Return raw non-empty secret strings configured on settings for redaction."""
        secrets: list[str] = []
        for fv in (self.gemini_api_key, self.tavily_api_key, self.operator_admin_token):
            if fv is not None and fv.get_secret_value():
                secrets.append(fv.get_secret_value())
        return secrets


def redact_secrets(text: str, extra_secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Mask known credential patterns and explicit configured secret strings."""
    redacted = text
    for secret in extra_secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED_SECRET]")
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted



@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime Settings instance."""
    return Settings()
