"""Unit tests for M8A PostgreSQL URL normalization, container hygiene, and deploy safety."""

from __future__ import annotations

import ssl
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import asyncpg.connect_utils as asyncpg_connect_utils  # type: ignore[import-untyped]
import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentforge.config import Settings
from agentforge.deployment import (
    DeploymentValidationError,
    build_uvicorn_cli_args,
    validate_production_readiness,
)
from agentforge.storage.db import (
    create_db_engine,
    is_postgresql_url,
    prepare_database_url_and_connect_args,
)
from agentforge.storage.models import GLOBAL_BUDGET_LOCK_ROW_ID, RuntimeState

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_postgres_url_normalization_and_neon_ssl_stripping() -> None:
    url, args = prepare_database_url_and_connect_args(
        "postgres://user:pass@ep-cool.neon.tech/agentforge?sslmode=require&channel_binding=require"
    )
    assert url == "postgresql+asyncpg://user:pass@ep-cool.neon.tech/agentforge"
    assert args == {"ssl": "require"}
    assert is_postgresql_url(url) is True

    url2, args2 = prepare_database_url_and_connect_args(
        "postgresql://user:pass@db.internal:5432/prod?sslmode=disable&application_name=af"
    )
    assert url2 == "postgresql+asyncpg://user:pass@db.internal:5432/prod?application_name=af"
    assert args2 == {"ssl": False}

    sql_url, sql_args = prepare_database_url_and_connect_args("sqlite+aiosqlite:///./local.db")
    assert sql_url == "sqlite+aiosqlite:///./local.db"
    assert sql_args == {"timeout": 30.0}

    # verify-full & verify-ca must translate cleanly for asyncpg without ~/.postgresql/root.crt.
    url_vf, args_vf = prepare_database_url_and_connect_args(
        "postgresql://user:pass@ep-cool.neon.tech/agentforge?sslmode=verify-full&channel_binding=require"
    )
    assert url_vf == "postgresql+asyncpg://user:pass@ep-cool.neon.tech/agentforge"
    assert args_vf == {"ssl": True}
    asyncpg_dsn_vf = url_vf.replace("postgresql+asyncpg://", "postgresql://", 1)
    _, parsed_vf, _ = asyncpg_connect_utils._parse_connect_arguments(
        dsn=asyncpg_dsn_vf,
        host=None,
        port=None,
        user=None,
        password=None,
        passfile=None,
        database=None,
        command_timeout=None,
        statement_cache_size=100,
        max_cached_statement_lifetime=0,
        max_cacheable_statement_size=1024,
        ssl=args_vf["ssl"],
        direct_tls=None,
        server_settings=None,
        target_session_attrs=None,
        krbsrvname=None,
        gsslib=None,
        service=None,
        servicefile=None,
    )
    assert isinstance(parsed_vf.ssl, ssl.SSLContext)
    assert parsed_vf.ssl.verify_mode == ssl.CERT_REQUIRED
    assert parsed_vf.ssl.check_hostname is True

    url_vca, args_vca = prepare_database_url_and_connect_args(
        "postgresql://user:pass@ep-cool.neon.tech/agentforge?sslmode=verify-ca"
    )
    assert url_vca == "postgresql+asyncpg://user:pass@ep-cool.neon.tech/agentforge"
    ctx_vca = cast(ssl.SSLContext, args_vca["ssl"])
    assert isinstance(ctx_vca, ssl.SSLContext)
    assert ctx_vca.verify_mode == ssl.CERT_REQUIRED
    assert ctx_vca.check_hostname is False

    # Verify Neon/PgBouncer -pooler endpoints automatically disable asyncpg statement cache.
    url_pool, args_pool = prepare_database_url_and_connect_args(
        "postgres://user:pass@ep-cool-pooler.us-east-2.aws.neon.tech/agentforge"
        "?sslmode=require&channel_binding=require"
    )
    assert (
        url_pool
        == "postgresql+asyncpg://user:pass@ep-cool-pooler.us-east-2.aws.neon.tech/agentforge"
    )
    assert args_pool == {"ssl": "require", "statement_cache_size": 0}

    # Verify SQLAlchemy creates an asyncpg engine cleanly with normalized URL + SSL args.
    eng = create_db_engine(
        "postgresql://user:pass@localhost:5432/testdb?sslmode=require&channel_binding=require"
    )
    assert eng.dialect.name == "postgresql"


def test_postgres_runtime_seed_uses_atomic_on_conflict_do_nothing() -> None:
    stmt = (
        pg_insert(RuntimeState)
        .values(
            id=GLOBAL_BUDGET_LOCK_ROW_ID,
            emergency_stop=False,
            updated_by="system",
            updated_reason="initial_seed",
            updated_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    pg_dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    compiled = str(stmt.compile(dialect=pg_dialect))
    assert "INSERT INTO runtime_state" in compiled
    assert "ON CONFLICT (id) DO NOTHING" in compiled


def test_production_readiness_rejects_wildcard_hosts_origins_and_disabled_dns() -> None:
    bad_host_cfg = Settings(env="production", allowed_hosts=["*"])
    with pytest.raises(DeploymentValidationError):
        validate_production_readiness(bad_host_cfg)

    bad_origin_cfg = Settings(
        env="production",
        allowed_hosts=["agentforge.fly.dev"],
        allowed_origins=["*"],
    )
    with pytest.raises(DeploymentValidationError):
        validate_production_readiness(bad_origin_cfg)

    bad_dns_cfg = Settings(
        env="production",
        allowed_hosts=["agentforge.fly.dev"],
        enable_dns_rebinding_protection=False,
    )
    with pytest.raises(DeploymentValidationError):
        validate_production_readiness(bad_dns_cfg)

    valid_prod_sqlite = Settings(
        env="production",
        database_url="sqlite+aiosqlite:///./agentforge.db",
        allowed_hosts=["agentforge.fly.dev"],
        allowed_origins=["https://agentforge.fly.dev"],
        uvicorn_workers=2,
    )
    warnings = validate_production_readiness(valid_prod_sqlite)
    assert any("SQLite" in w for w in warnings)
    assert any("uvicorn_workers=1" in w for w in warnings)

    valid_prod_pg = Settings(
        env="production",
        database_url="postgresql+asyncpg://user:pass@db.internal:5432/agentforge",
        allowed_hosts=["agentforge.fly.dev"],
        allowed_origins=["https://agentforge.fly.dev"],
        trusted_proxy_ips=["172.16.0.0/12"],
    )
    assert validate_production_readiness(valid_prod_pg) == []


def test_uvicorn_cli_args_align_proxy_header_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", "9090")

    direct_cfg = Settings(env="production", allowed_hosts=["example.org"], trusted_proxy_ips=[])
    direct_args = build_uvicorn_cli_args(direct_cfg)
    assert "--no-proxy-headers" in direct_args
    assert "--port" in direct_args and "9090" in direct_args
    assert "--forwarded-allow-ips" not in direct_args

    proxied_cfg = Settings(
        env="production",
        allowed_hosts=["example.org"],
        trusted_proxy_ips=["172.16.0.0/12", "fdaa::/16"],
    )
    proxied_args = build_uvicorn_cli_args(proxied_cfg)
    assert "--proxy-headers" in proxied_args
    assert "--forwarded-allow-ips" in proxied_args
    idx = proxied_args.index("--forwarded-allow-ips")
    assert proxied_args[idx + 1] == "172.16.0.0/12,fdaa::/16"


def test_dockerfile_and_dockerignore_security_invariants() -> None:
    dockerignore_text = (_REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for required_ignore in (".env", ".venv", "*.db", ".git"):
        assert required_ignore in dockerignore_text

    dockerfile_text = (_REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER agentforge" in dockerfile_text
    assert "HEALTHCHECK" in dockerfile_text
    assert "agentforge.deployment" in dockerfile_text
    assert "requirements.lock" in dockerfile_text


def test_render_blueprint_enforces_strict_zero_cost_free_tier() -> None:
    render_yaml = (_REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "plan: free" in render_yaml
    assert "runtime: docker" in render_yaml
    assert "plan: starter" not in render_yaml
    assert "basic-256mb" not in render_yaml
    assert "\ndatabases:" not in render_yaml
    assert "AGENTFORGE_DATABASE_URL" in render_yaml
    assert "AGENTFORGE_UVICORN_WORKERS" in render_yaml
    assert "AGENTFORGE_ALLOWED_HOSTS" in render_yaml


def test_neon_env_aliases_and_unpooled_migration_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTFORGE_DATABASE_URL", raising=False)
    monkeypatch.delenv("AGENTFORGE_DATABASE_URL_UNPOOLED", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@ep-cool-pooler.us-east-2.aws.neon.tech/neondb")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "postgresql://u:p@ep-cool.us-east-2.aws.neon.tech/neondb")

    cfg = Settings()
    assert cfg.database_url == "postgresql://u:p@ep-cool-pooler.us-east-2.aws.neon.tech/neondb"
    assert cfg.migration_database_url == "postgresql://u:p@ep-cool.us-east-2.aws.neon.tech/neondb"

    monkeypatch.setenv("AGENTFORGE_DATABASE_URL", "sqlite+aiosqlite:///./override.db")
    cfg_override = Settings()
    assert cfg_override.database_url == "sqlite+aiosqlite:///./override.db"
