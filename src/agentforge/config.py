"""Application configuration and secret-redacting logging utilities."""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME = "AgentForge"
APP_VERSION = "0.1.0"
MILESTONE_ID = "M9"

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
        populate_by_name=True,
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

    # Persistence & Worker durability settings (M2 / Neon Lakebase Postgres)
    database_url: str = Field(
        default="sqlite+aiosqlite:///./agentforge.db",
        validation_alias=AliasChoices("AGENTFORGE_DATABASE_URL", "DATABASE_URL"),
    )
    database_url_unpooled: str | None = Field(
        default=None,
        validation_alias=AliasChoices("AGENTFORGE_DATABASE_URL_UNPOOLED", "DATABASE_URL_UNPOOLED"),
    )
    worker_lease_seconds: int = Field(default=30, ge=2, le=600)
    worker_heartbeat_seconds: float = Field(default=5.0, ge=0.2, le=120.0)
    max_job_recovery_attempts: int = Field(default=2, ge=1, le=10)
    retention_hours: int = Field(default=72, ge=1, le=24 * 365)

    # Queue, budget & abuse controls (M2)
    max_queued_jobs: int = Field(default=10, ge=1, le=1000)
    max_active_jobs: int = Field(default=2, ge=1, le=50)
    default_job_budget_tokens: int = Field(default=60_000, ge=100)
    default_job_budget_usd: float = Field(default=0.50, gt=0.0)
    global_24h_budget_tokens: int = Field(default=500_000, ge=100)
    global_24h_budget_usd: float = Field(default=5.00, gt=0.0)
    emergency_stop: bool = False

    # Initial Gemini Provider settings (M2+)
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_timeout_seconds: float = Field(default=30.0, gt=0.1, le=300.0)
    gemini_max_retries: int = Field(default=2, ge=0, le=5)
    gemini_retry_base_delay_seconds: float = Field(default=0.5, ge=0.0, le=30.0)
    gemini_input_cost_per_million_usd: float = Field(default=0.30, ge=0.0)
    gemini_output_cost_per_million_usd: float = Field(default=2.50, ge=0.0)
    provider_circuit_breaker_failures: int = Field(default=5, ge=1, le=50)
    provider_circuit_breaker_cooldown_seconds: float = Field(default=60.0, ge=1.0, le=3600.0)

    # Web retrieval, SSRF & primitive math evaluator bounds (M3)
    ssrf_connect_timeout_seconds: float = Field(default=5.0, gt=0.1, le=60.0)
    ssrf_read_timeout_seconds: float = Field(default=10.0, gt=0.1, le=120.0)
    ssrf_total_timeout_seconds: float = Field(default=15.0, gt=0.5, le=180.0)
    ssrf_max_redirects: int = Field(default=3, ge=0, le=10)
    ssrf_max_response_bytes: int = Field(default=512 * 1024, ge=1024, le=10 * 1024 * 1024)
    ssrf_max_cleaned_chars: int = Field(default=50_000, ge=500, le=500_000)
    tavily_search_timeout_seconds: float = Field(default=12.0, gt=0.5, le=60.0)
    math_max_expr_length: int = Field(default=512, ge=16, le=4096)
    math_max_ast_nodes: int = Field(default=128, ge=8, le=1024)
    math_max_ast_depth: int = Field(default=16, ge=2, le=64)
    math_max_exponent: int = Field(default=64, ge=1, le=1024)
    math_max_abs_number: float = Field(default=1e18, gt=0.0)

    # Orchestration & bounded DAG parallelism settings (M4)
    max_concurrent_specialists: int = Field(default=3, ge=1, le=10)
    max_dag_nodes: int = Field(default=8, ge=1, le=24)
    max_dag_depth: int = Field(default=5, ge=1, le=12)
    max_specialist_steps: int = Field(default=4, ge=1, le=12)
    max_replans: int = Field(default=2, ge=0, le=5)

    # Messaging, loop caps & isolated verification settings (M5)
    max_messages_per_job: int = Field(default=30, ge=2, le=500)
    max_pair_exchanges: int = Field(default=3, ge=1, le=20)
    max_claim_revisions: int = Field(default=2, ge=0, le=5)
    max_claims_per_job: int = Field(default=30, ge=1, le=200)

    # Background dispatcher & NAT-aware rate limiting (M7)
    enable_background_worker: bool = True
    worker_poll_interval_seconds: float = Field(default=0.1, ge=0.02, le=10.0)
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_requests_per_window: int = Field(default=120, ge=2, le=10_000)
    max_concurrent_sse_streams: int = Field(default=8, ge=1, le=128)
    trusted_proxy_ips: list[str] = Field(default_factory=list)
    trusted_proxy_hops: int = Field(default=1, ge=1, le=8)

    # Deployment & PostgreSQL test configuration (M8A)
    test_postgres_url: str | None = None
    uvicorn_workers: int = Field(default=1, ge=1, le=4)

    # Pluggable small open-weight / OpenAI-compatible provider settings (M9)
    llm_provider: Literal["gemini", "openai_compatible"] = "gemini"
    oss_base_url: str | None = None
    oss_model: str = "qwen2.5:7b-instruct"
    oss_timeout_seconds: float = Field(default=60.0, gt=0.5, le=300.0)
    oss_max_retries: int = Field(default=1, ge=0, le=5)
    oss_use_json_schema: bool = False
    oss_input_cost_per_million_usd: float = Field(default=0.0, ge=0.0)
    oss_output_cost_per_million_usd: float = Field(default=0.0, ge=0.0)

    # Secrets (never logged, committed, or returned over API/MCP).
    gemini_api_key: SecretStr | None = None
    tavily_api_key: SecretStr | None = None
    operator_admin_token: SecretStr | None = None
    oss_api_key: SecretStr | None = None

    @property
    def migration_database_url(self) -> str:
        """Return direct (non-pooled) DB URL for schema migrations when configured."""
        if self.database_url_unpooled and self.database_url_unpooled.strip():
            return self.database_url_unpooled.strip()
        return self.database_url

    def active_secrets(self) -> list[str]:
        """Return raw non-empty secret strings configured on settings for redaction."""
        secrets: list[str] = []
        for field_value in (
            self.gemini_api_key,
            self.tavily_api_key,
            self.operator_admin_token,
            self.oss_api_key,
        ):
            if field_value is not None:
                raw = field_value.get_secret_value()
                if raw:
                    secrets.append(raw)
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


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs credentials and binds correlation_id onto log records."""

    def __init__(self, extra_secrets: list[str] | tuple[str, ...] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in extra_secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) == 5
        ):
            # Preserve Uvicorn's 5-tuple access-log args so AccessFormatter can unpack them
            # while still redacting secrets in URL paths/query strings across all handlers.
            record.msg = redact_secrets(str(record.msg), self._extra_secrets)
            record.args = tuple(
                redact_secrets(arg, self._extra_secrets) if isinstance(arg, str) else arg
                for arg in record.args
            )
        else:
            try:
                rendered = record.getMessage()
            except Exception:
                rendered = str(record.msg)
            record.msg = redact_secrets(rendered, self._extra_secrets)
            # Clear args after formatting so Python's Formatter does not re-interpolate raw secrets.
            record.args = None
        if not hasattr(record, "correlation_id") or getattr(record, "correlation_id", None) is None:
            record.correlation_id = correlation_id_var.get() or "-"
        return True


class JsonLogFormatter(logging.Formatter):
    """Structured single-line JSON log formatter preserving redacted messages."""

    def __init__(self, extra_secrets: list[str] | tuple[str, ...] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in extra_secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        corr_id = getattr(record, "correlation_id", None) or correlation_id_var.get() or "-"
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": corr_id,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = redact_secrets(
                self.formatException(record.exc_info), self._extra_secrets
            )
        return json.dumps(payload, ensure_ascii=True)


def configure_logging(settings: Settings) -> SecretRedactingFilter:
    """Attach secret-redacting log filter and optional JSON formatter across loggers."""
    secrets = settings.active_secrets()
    redactor = SecretRedactingFilter(secrets)
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, settings.log_level))

    if settings.json_logging and not root_logger.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(JsonLogFormatter(secrets))
        root_logger.addHandler(stream_handler)

    target_loggers = [
        root_logger,
        logging.getLogger("agentforge"),
        logging.getLogger("uvicorn"),
        logging.getLogger("uvicorn.error"),
        logging.getLogger("uvicorn.access"),
    ]
    for target_logger in target_loggers:
        for existing in list(target_logger.filters):
            if isinstance(existing, SecretRedactingFilter):
                target_logger.removeFilter(existing)
        target_logger.addFilter(redactor)
        for handler in target_logger.handlers:
            for existing in list(handler.filters):
                if isinstance(existing, SecretRedactingFilter):
                    handler.removeFilter(existing)
            handler.addFilter(redactor)
            if settings.json_logging:
                handler.setFormatter(JsonLogFormatter(secrets))

    return redactor


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime Settings instance."""
    return Settings()
