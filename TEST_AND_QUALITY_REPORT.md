# AgentForge — Test and Quality Report

**Latest Verified Milestone:** Stage 1 CI + Packaging Prep & Stage 6 Responsive `/dashboard` (`124 passed, 3 skipped` in Agent Subshell; `3/3` Local PG Passed in User Manual Run in `5.82s`; Wheel Static Assets Verified; Docker Desktop Daemon Inactive Locally)  
**Target Directory:** `C:\Projects\agentforge` (`Python 3.12.10`)

---

## 1. Exact Verification Commands Executed (Stage 1 + Stage 6 Closure)

### Agent Subshell Verification Run
| Check | Exact Command | Exit Code | Result Summary |
| :--- | :--- | :--- | :--- |
| **Lint / Format** | `.\.venv\Scripts\ruff.exe check .` | `0` | `All checks passed!` |
| **Package Type Check (`src`)** | `.\.venv\Scripts\mypy.exe src/agentforge` | `0` | `Success: no issues found in 54 source files` |
| **Full Strict Type Check (`src` + `tests`)** | `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 74 source files` |
| **Full Test Suite (M1–M9 + Dashboard Incl. Real MCP Client & Live Gemini)** | `.\.venv\Scripts\pytest.exe -v` | `0` | **`124 passed`** (`0 failed`, **`3 skipped`** live PostgreSQL tests — `AGENTFORGE_TEST_POSTGRES_URL` unset in agent shell / `.env`) |
| **Wheel Static Asset Check** | `python -m pip wheel --no-deps .` | `0` | Built wheel verified containing `dashboard.html`, `dashboard.css`, `dashboard.js` (`3/3`) |
| **Live Gemini Free-Tier Benchmark & Calibration Run** | `.\.venv\Scripts\python.exe -m agentforge.evaluation --provider gemini --pace-seconds 4.3` | `0` | `12/15` Team vs `12/15` Baseline (`57` verified vs `0`, `6–4–5` blind judge, `TP=8, FP=0, TN=8, FN=0`, `5/5` sealed probes) -> saved in [docs/EVALUATION_REPORT.md](file:///C:/Projects/agentforge/docs/EVALUATION_REPORT.md) |
| **M8A Zero-Cost Memory Measure** | `create_app()` Python RSS via `GetProcessMemoryInfo` | `0` | `RSS_MB=121.09` (`PRIVATE_MB=104.31`), well inside Render Free `512 MB RAM` |
| **Isolated PostgreSQL Gate Suite (Agent Subshell)** | `.\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py` | `0` | **`0 executed, 3 skipped`** (`PROC_SET=False`, `SETTINGS_SET=False`) |
| **Git Ignore Check** | `git check-ignore -v .env .venv agentforge.db` | `0` | `.gitignore:7:.env`, `.gitignore:2:.venv/`, `.gitignore:26:*.db` |
| **Git Status** | `git status --short` | `0` | Clean untracked source, config, migration, packaging, and documentation files only; zero commits |

### User Manual Terminal Run Against Isolated Local PostgreSQL 18 (`127.0.0.1:5432` / `agentforge_m8a_test` / `agentforge_test_role`)
| Check | Exact Command | Result Summary |
| :--- | :--- | :--- |
| **Isolated PostgreSQL 18 Gate Suite** | `pytest -v tests/integration/test_m8a_postgres_concurrency.py` | **`3 passed, 0 failed, 0 skipped, in 5.82s`** (**LIVE POSTGRESQL VERIFIED — User Manual Run**) |

---

## 2. Pytest Breakdown (124 Passed, 0 Failed, 3 Skipped)

### M1 + M7 Transport & Contract Suite (`11 / 11 Passed` + `6 / 6 Unit`)
- `tests/unit/test_config_and_redaction.py`: `6 / 6` passed.
- `tests/mcp_contract/test_streamable_http_mcp.py`: `11 / 11` passed (`ping`, `server_info`, `run_task`, `get_task_status`, `get_task_result`, `get_task_trace`, `run_single_agent`, `compare_runs` listed over real Python `mcp` `Client`, Host `421`, Origin `403`, body size `413`, no `307`).

### M2 Regression + Live Gemini Verification (`14 / 14 Passed`)
- `tests/unit/test_m2_logging_and_dialect_sql.py`: `3 / 3` passed.
- `tests/integration/test_m2_migrations_and_budgets.py`: `6 / 6` passed.
- `tests/integration/test_m2_crash_recovery_and_gemini.py`: `5 / 5` passed including live `gemini-3.5-flash-lite` smoke check.

### M3 Regression — Deterministic Math, Registry, SSRF & `SourceStore` (`57 / 57 Passed`)
- `tests/unit/test_m3_math_and_registry.py`: `21 / 21` passed.
- `tests/integration/test_m3_ssrf_and_sourcestore.py`: `36 / 36` passed.

### M4 Regression — Lead Triage, Dynamic `SpecialistSpec` & `TaskDAG` (`5 / 5 Passed`)
- `tests/integration/test_m4_orchestration_dag.py`: `5 / 5` passed including live `gemini-3.5-flash-lite` Lead triage & planning.

### M5 Regression — Peer `MessageBus` & Isolated 3-Way Verification (`5 / 5 Passed`)
- `tests/integration/test_m5_messaging_and_verification.py`: `5 / 5` passed including self vs cross-specialist contradiction detection regression (`test_contradiction_checker_distinguishes_self_vs_cross_and_preserves_consistent`) and live `gemini-3.5-flash-lite` verification.

### M6 Regression — Crash Recovery & `PARTIAL` Synthesis (`4 / 4 Passed`)
- `tests/integration/test_m6_recovery_and_synthesis.py`: `4 / 4` passed including multi-stage crash resumption & live `gemini-3.5-flash-lite` pipeline check.

### M7 Public MCP Task Tools, 12-Field Contract, Rate Limiting & Parity Baseline (`tests/integration/test_m7_mcp_tools_and_baseline.py` — `4 / 4 Passed`)
- `test_mcp_run_task_12_field_contract_baseline_and_compare_runs` — connects via real Python `mcp` `Client` over localhost Streamable HTTP `/mcp`; proves `run_task` returns `QUEUED` + `job_id` in `< 2.0s` (`AC-01`, `AC-02`) with idempotency deduplication; verifies background `BackgroundJobDispatcher` completion, strict 12-field `get_task_result` schema (`verified_findings == 2`, Google key secret redacted as `[REDACTED_GOOGLE_KEY]`), `get_task_trace` contents, `run_single_agent` parity execution (`SingleAgentBaseline`), and `compare_runs` metrics (`verified_findings_delta == 2`).
- `test_cross_job_isolation_and_operator_emergency_stop_via_mcp` — verifies no `EMERGENCY_STOP` mutation tool exists on `/mcp`, unknown/malformed `job_id`s fail cleanly with `is_error=True` on all inspection/comparison tools revealing zero cross-job data, and operator-activated `EMERGENCY_STOP` cleanly blocks new `run_task` & `run_single_agent` submissions.
- `test_nat_friendly_rate_limiting_and_xff_spoof_resistance` — verifies `extract_client_ip` unit logic, proves spoofed `X-Forwarded-For` headers from untrusted peers fail to bypass HTTP `429` (`Retry-After` & `X-RateLimit-Remaining`), proves `/health` stays unthrottled (`200 OK`), and confirms separate `X-Forwarded-For` client IPs behind an authorized trusted proxy receive independent NAT buckets.
- `test_live_gemini_mcp_end_to_end_if_configured` — **PASSED LIVE** via real Google AI Studio `gemini-3.5-flash-lite` over `/mcp`: `run_task` returns `< 2.0s`, background worker completes cleanly (`100` in `final_answer`), 12-field `get_task_result` and billing-populated `get_task_trace` verified end-to-end.

### M8A Production PostgreSQL Driver, TLS Translation & Zero-Cost Packaging (`tests/unit/test_m8a_deployment_readiness.py` — `6 / 6 Passed`)
- `test_postgres_url_normalization_and_neon_ssl_stripping` — verifies `postgres://` / `postgresql://` conversion to `postgresql+asyncpg://`, strips `channel_binding=require`, sets `statement_cache_size=0` for Neon/PgBouncer `-pooler.` hostnames, translates `sslmode=disable`/`require`/`verify-ca`/`verify-full` cleanly for `asyncpg`, and instantiates an asyncpg SQLAlchemy engine.
- `test_postgres_runtime_seed_uses_atomic_on_conflict_do_nothing` — compiles PostgreSQL `INSERT ... ON CONFLICT (id) DO NOTHING` SQL for idempotent `runtime_state` seeding.
- `test_production_readiness_rejects_wildcard_hosts_origins_and_disabled_dns` — enforces fail-closed startup checks in [`validate_production_readiness`](file:///C:/Projects/agentforge/src/agentforge/deployment.py).
- `test_uvicorn_cli_args_align_proxy_header_trust` — verifies `--no-proxy-headers` when `trusted_proxy_ips=[]` vs explicit `--proxy-headers --forwarded-allow-ips=...` alignment.
- `test_dockerfile_and_dockerignore_security_invariants` — verifies `.dockerignore` blocks `.env`, `.venv`, and `*.db`, and `Dockerfile` runs under non-root `USER agentforge` with `HEALTHCHECK`.
- `test_render_blueprint_enforces_strict_zero_cost_free_tier` — enforces `plan: free` and absence of paid `starter`/`basic-256mb`/`databases:` blocks in `render.yaml`.


