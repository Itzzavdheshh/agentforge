"""Production deployment configuration validation and Uvicorn launcher."""

from __future__ import annotations

import logging
import os
import subprocess
import sys

from agentforge.config import Settings, configure_logging, get_settings
from agentforge.storage.db import is_sqlite_url

logger = logging.getLogger(__name__)


class DeploymentValidationError(ValueError):
    """Raised when public deployment settings violate mandatory host/proxy/origin controls."""


def validate_production_readiness(settings: Settings) -> list[str]:
    """Enforce mandatory security controls for public hosting and return non-fatal warnings."""
    warnings: list[str] = []

    if settings.env == "production":
        if not settings.enable_dns_rebinding_protection:
            raise DeploymentValidationError(
                "enable_dns_rebinding_protection MUST remain True in production."
            )
        if not settings.allowed_hosts or any(
            h.strip() in ("*", "*:*") for h in settings.allowed_hosts
        ):
            raise DeploymentValidationError(
                "Wildcard or empty allowed_hosts is forbidden in production; specify exact domains."
            )
        if any(o.strip() == "*" for o in settings.allowed_origins):
            raise DeploymentValidationError(
                "Wildcard allowed_origins='*' is forbidden in production."
            )
        if is_sqlite_url(settings.database_url):
            warnings.append(
                "Production env uses SQLite; switch AGENTFORGE_DATABASE_URL to managed "
                "PostgreSQL before multi-worker or ephemeral container deployment."
            )
        if settings.uvicorn_workers > 1 and settings.rate_limit_enabled:
            warnings.append(
                "SlidingWindowRateLimiter is in-memory per process; keep uvicorn_workers=1 "
                "unless using external edge rate limiting."
            )
    return warnings


def build_uvicorn_cli_args(settings: Settings) -> list[str]:
    """Build Uvicorn CLI args keeping proxy header trust strictly aligned with settings."""
    port = int(os.environ.get("PORT", settings.port))
    host = "0.0.0.0" if settings.env == "production" else settings.host
    args = [
        "agentforge.main:app",
        "--host",
        host,
        "--port",
        str(port),
        "--workers",
        str(settings.uvicorn_workers),
    ]
    if settings.trusted_proxy_ips:
        args.extend(
            [
                "--proxy-headers",
                "--forwarded-allow-ips",
                ",".join(ip.strip() for ip in settings.trusted_proxy_ips if ip.strip()),
            ]
        )
    else:
        args.append("--no-proxy-headers")
    return args


def main() -> int:
    """Validate config, apply Alembic migrations cleanly, and launch Uvicorn."""
    settings = get_settings()
    configure_logging(settings)
    warnings = validate_production_readiness(settings)
    for warn in warnings:
        logger.warning("Deployment warning: %s", warn)

    alembic_res = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=False,
    )
    if alembic_res.returncode != 0:
        logger.error("Alembic upgrade head failed with exit code %d", alembic_res.returncode)
        return int(alembic_res.returncode)

    uvicorn_cmd = [sys.executable, "-m", "uvicorn", *build_uvicorn_cli_args(settings)]
    proc = subprocess.run(uvicorn_cmd, check=False)
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
