# AgentForge — Test and Quality Report

**Latest Verified Milestone:** Final Dashboard Polish (Improvements A–D) + Neon `DATABASE_URL` Wiring (`127 passed, 0 failed, 3 skipped` in `pytest -v`, `122 passed, 3 skipped, 5 deselected` in offline `-k "not live_gemini"`, plus prior `3/3` Local PG Passed in User Manual Run in `5.82s`; Baseline `991c93e` Verified Live on Render)  
**Target Directory:** `C:\Projects\agentforge` (`Python 3.12.10`)

---

## 1. Exact Verification Commands Executed (Dashboard Polish & Final Audit — `2026-12-07`)

### Agent Subshell Verification Run
| Check | Exact Command | Exit Code | Result Summary |
| :--- | :--- | :--- | :--- |
| **Lint / Format** | `.\.venv\Scripts\ruff.exe check .` | `0` | `All checks passed!` |
| **Package Type Check (`src`)** | `.\.venv\Scripts\mypy.exe src/agentforge` | `0` | `Success: no issues found in 54 source files` |
| **Full Strict Type Check (`src` + `tests`)** | `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 74 source files` |
| **Neon Config Plan + Compile Check** | `npm run build` (`neon config plan && python -m compileall -q src tests`) | `0` | Branch `production` synced; Python compile clean |
| **Dashboard JS Syntax + DOM Behavior** | `node --check src/agentforge/static/dashboard.js` + Node VM DOM harness | `0` | JS syntax valid; `JS_DOM_VERIFICATION: PASS` (demo no auto-submit, failure/retry card, no fake source on `REASONED`, filters/search/collapse/expand) |
| **Offline CI-Equivalent Test Suite** | `$env:AGENTFORGE_ENV="test"; .\.venv\Scripts\pytest.exe -q -k "not live_gemini"` | `0` | **`122 passed, 3 skipped, 5 deselected`** in `97.19s` |
| **Full Test Suite (M1–M9 + Neon + Dashboard + Polish + Live Gemini)** | `.\.venv\Scripts\pytest.exe -v` | `0` | **`127 passed, 0 failed, 3 skipped`** in `140.18s` (`3 skipped` live PostgreSQL concurrency tests — `AGENTFORGE_TEST_POSTGRES_URL` unset in agent shell / `.env`) |
| **Live Gemini Free-Tier Benchmark & Calibration Run (M9 Historical)** | `.\.venv\Scripts\python.exe -m agentforge.evaluation --provider gemini --pace-seconds 4.3` | `0` | `12/15` Team vs `12/15` Baseline (`57` verified vs `0`, `6–4–5` blind judge, `TP=8, FP=0, TN=8, FN=0`, `5/5` sealed probes) -> preserved in [docs/EVALUATION_REPORT.md](file:///C:/Projects/agentforge/docs/EVALUATION_REPORT.md) |
| **Isolated PostgreSQL Gate Suite (Agent Subshell)** | `.\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py` | `0` | **`0 executed, 3 skipped`** (`AGENTFORGE_TEST_POSTGRES_URL` unset to protect live Neon `production`) |
| **Git Ignore Check** | `git check-ignore -v .env .venv agentforge.db` | `0` | `.gitignore:7:.env`, `.gitignore:2:.venv/`, `.gitignore:26:*.db` |
| **Live Deployment Probes (`991c93e` Baseline on Render + Neon)** | `httpx` + `mcp.Client("https://agentforge-q7sc.onrender.com/mcp", mode="auto")` | `0` | `/health` `200`, `/ready` `200` (`database: ok`), `/dashboard` `200`, `/api/overview` `200`, `/mcp` 8/8 tools + `ping` + `run_task` (`COMPLETED`, `2` verified) + `run_single_agent` (`COMPLETED`, `0` verified) + `compare_runs` (`verified_findings_delta=2`) |

### User Manual Terminal Run Against Isolated Local PostgreSQL 18 (`127.0.0.1:5432` / `agentforge_m8a_test` / `agentforge_test_role`)
| Check | Exact Command | Result Summary |
| :--- | :--- | :--- |
| **Isolated PostgreSQL 18 Gate Suite** | `pytest -v tests/integration/test_m8a_postgres_concurrency.py` | **`3 passed, 0 failed, 0 skipped, in 5.82s`** (**LIVE POSTGRESQL VERIFIED — User Manual Run**) |

---

## 2. Pytest Breakdown (127 Passed, 0 Failed, 3 Skipped)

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

### M8A Production PostgreSQL Driver, Neon Wiring, TLS Translation & Zero-Cost Packaging (`tests/unit/test_m8a_deployment_readiness.py` — `7 / 7 Passed`)
- `test_postgres_url_normalization_and_neon_ssl_stripping` — verifies `postgres://` / `postgresql://` conversion to `postgresql+asyncpg://`, strips `channel_binding=require`, sets `statement_cache_size=0` for Neon/PgBouncer `-pooler.` hostnames, translates `sslmode=disable`/`require`/`verify-ca`/`verify-full` cleanly for `asyncpg`, and instantiates an asyncpg SQLAlchemy engine.
- `test_postgres_runtime_seed_uses_atomic_on_conflict_do_nothing` — compiles PostgreSQL `INSERT ... ON CONFLICT (id) DO NOTHING` SQL for idempotent `runtime_state` seeding.
- `test_production_readiness_rejects_wildcard_hosts_origins_and_disabled_dns` — enforces fail-closed startup checks in [`validate_production_readiness`](file:///C:/Projects/agentforge/src/agentforge/deployment.py).
- `test_uvicorn_cli_args_align_proxy_header_trust` — verifies `--no-proxy-headers` when `trusted_proxy_ips=[]` vs explicit `--proxy-headers --forwarded-allow-ips=...` alignment.
- `test_dockerfile_and_dockerignore_security_invariants` — verifies `.dockerignore` blocks `.env`, `.venv`, and `*.db`, and `Dockerfile` runs under non-root `USER agentforge` with `HEALTHCHECK`.
- `test_render_blueprint_enforces_strict_zero_cost_free_tier` — enforces `plan: free` and absence of paid `starter`/`basic-256mb`/`databases:` blocks in `render.yaml`.
- `test_neon_env_aliases_and_unpooled_migration_url` — verifies `DATABASE_URL` and `DATABASE_URL_UNPOOLED` aliases resolve cleanly across runtime settings and Alembic migrations (`5c44f24`).

### M8A Worker Lifecycle, Render Free Limits & Zero-Cost Guards (`tests/integration/test_m8a_worker_lifecycle_and_free_tier.py` — `5 / 5 Passed`)
- `test_dispatcher_periodic_orphan_recovery_after_fast_restart` — stops mid-specialist while lease still active, restarts immediately (`< lease_seconds`), confirms `_dispatch_loop` periodic recovery re-queues orphan after lease expiration (`ORPHAN_RECOVERY_REQUEUED`, `UNCERTAIN_OUTCOME` recorded, `PIPELINE_PLAN_CHECKPOINT` reused once) and completes cleanly.
- `test_render_free_sleep_halts_work_and_hits_interrupted_on_recovery_cap` — proves disconnected client `/mcp` submit followed by container spin-down freezes execution at `0` progress (cannot self-wake), and exceeding `max_job_recovery_attempts` (`2`) transitions cleanly to terminal `INTERRUPTED` surfaced via `get_task_status` / `get_task_result`.
- `test_single_agent_uncheckpointed_orphan_transitions_to_interrupted` — confirms uncheckpointed `SingleAgentBaseline` orphan recovery transitions safely to `INTERRUPTED`.
- `test_gemini_free_tier_429_exhaustion_releases_ledger_and_has_no_paid_tools` — verifies persistent `429 RESOURCE_EXHAUSTED` exhausts retries with zero fallback tier/provider, releases all ledger reservations (`actual_tokens=0, reserved_tokens=0`), and confirms `_default_invoke` sends `tools=None` (zero Google Search grounding / URL context) targeting `gemini-3.5-flash-lite`.
- `test_mcp_anonymous_caller_budget_caps_prevent_single_job_quota_exhaustion` — confirms unauthenticated `/mcp` callers cannot request `budget_tokens` or `budget_usd` exceeding configured `default_job_budget_*` limits.

### M8A Live PostgreSQL MVCC Concurrency Suite (`tests/integration/test_m8a_postgres_concurrency.py`)
- **User Manual Terminal Run (`agentforge_m8a_test`, PostgreSQL 18, `agentforge_test_role`):** **`3 passed, 0 failed, 0 skipped in 5.82s` — LIVE POSTGRESQL VERIFIED (User Run):**
  - `test_postgres_alembic_upgrade_downgrade_upgrade_cycle` — **PASSED** (User manual run)
  - `test_postgres_concurrent_budget_reservations_for_update_lock` — **PASSED** (User manual run)
  - `test_postgres_skip_locked_worker_claim_orphan_recovery_and_bus` — **PASSED** (User manual run)
- **Agent Subshell Re-Run:** **`0 executed, 3 skipped`** (`PROC_SET=False`, `SETTINGS_SET=False` — `AGENTFORGE_TEST_POSTGRES_URL` remains unset in agent process env and `.env`, so independent agent confirmation is still pending).

### M9 OpenAI-Compatible OSS Adapter, Blind Evaluation, FP/FN Calibration & Blank-Revision Resilience (`tests/integration/test_m9_evaluation_and_oss_provider.py` — `5 / 5 Passed`)
- `test_openai_compatible_provider_http_wire_fences_and_ledger_classification` — verifies HTTP `/chat/completions` payload construction, markdown code-fence stripping (`extract_json_text`), bounded retry on `429`, conservative zero-retry `UNCERTAIN_OUTCOME` on `502`/`ReadTimeout`, secret redaction (`redact_secrets`), and preserving `GeminiProvider` default factory routing.
- `test_oss_simulated_small_model_team_vs_baseline_head_to_head` — simulates a compact `Qwen2.5-7B` model over `OpenAICompatibleProvider` hitting a hallucination trap in `SingleAgentBaseline` (`0/1`) while `ResearchPipeline` team + deterministic verification enforces grounded output (`1/1`).
- `test_reviewer_fp_fn_calibration_and_confusion_matrix` — runs all `16` golden claims across `SOURCED`, `COMPUTED`, `REASONED`, and `CONTRADICTION` (`TP=8, FP=0, TN=8, FN=0`), asserting fail-closed `REMOVED` on cross-job citation tampering, math mismatches, and code injection (`src_cross_job_leak`, `cmp_invalid_mismatch`, `cmp_invalid_code_injection`).
- `test_m9_dataset_blind_pair_scoring_and_5_sealed_probes` — validates `DATASET_VERSION = "agentforge-m9-eval-v1"`, `15` prompts (`5` domains × `3`), anonymized blind pair provenance scrubbing, abstention gating, full deterministic evaluation (`15/15`), `5/5` sealed readiness probes (`sealed_03` isolated on `sealed_03_mcp.db`), and Markdown report generation.
- `test_blank_claim_revision_draft_fails_closed_without_crashing_job` — regression test for the `pol_03` live failure mode confirming an empty `revised_claim_text=""` with `unable_to_verify_note` marks that claim `UNVERIFIED` cleanly without raising `ValidationError` or aborting peer `VERIFIED` claims.

### Stage 1, Stage 6 & Dashboard Polish Suite (`tests/integration/test_dashboard_and_security.py` — `4 / 4 Passed`)
- `test_dashboard_ui_task_lifecycle_compare_and_security` — verifies `/` & `/dashboard` HTML + `/dashboard/assets/dashboard.{css,js}`, CSP (`script-src 'self'`), `X-Frame-Options: DENY`, `nosniff`, `/api/overview` (zero secret/ID leakage), CSRF `415`/`403`, Host `421`, Origin `403`, opaque `404` on invalid/missing `job_id`, caller budget ceiling `400`, full `POST /api/tasks` -> `/status` -> `/result` -> `/trace` -> `/api/compare` lifecycle, `/api/tasks/summaries`, operator `EMERGENCY_STOP` submission block, and `429` rate limit.
- `test_ci_workflow_and_render_rate_limit_invariants` — verifies `.github/workflows/ci.yml` has zero `schedule:` triggers and runs Ruff/Mypy/Pytest/Docker build, `render.yaml` retains `plan: free` & `AGENTFORGE_RATE_LIMIT_REQUESTS_PER_WINDOW`, and `requirements.lock` qualifies `pywin32` for Windows (`sys_platform == "win32"`).
- `test_partial_task_retry_preserves_completed_branch_and_guards_duplicates_and_cooldown` — verifies partial failure classification, completed branch preservation across `POST /api/tasks/{job_id}/retry`, atomic `409 Conflict` duplicate-click guard, circuit cooldown gating (`cooldown_remaining_seconds`), and honest non-retryable rejection on permanent `401` provider config failures.
- `test_evidence_classification_and_demo_trace_controls` — verifies `SOURCED` (`EXTERNAL_SOURCE`), `COMPUTED` (`DETERMINISTIC_MATH`), and `REASONED` (`LOGICAL_REASONING`) distinctions across Results, Verified Findings, Execution Trace claims & revisions (zero fabricated attributions on `REASONED`), and dashboard HTML elements for **Try a Demo Task** + trace filters/collapsible panels.

---

## 3. Independent Review Findings & Fixes Applied (M8A & M9)

1. **`claim_next_job` PostgreSQL MVCC `max_active_jobs` Capacity Race Fixed ([`jobs/queue.py`](file:///C:/Projects/agentforge/src/agentforge/jobs/queue.py)):** Under PostgreSQL `READ COMMITTED`, concurrent workers calling `claim_next_job()` could run `COUNT(*)` simultaneously against the same snapshot and both proceed to `FOR UPDATE SKIP LOCKED`, breaching `max_active_jobs`. Added `build_claim_capacity_lock_query()` acquiring `FOR UPDATE` on singleton `operator_controls` inside the claim transaction (lock-cycle free vs `global_24h_budget` -> `jobs` reservations), verified via dialect compilation tests in `test_m2_logging_and_dialect_sql.py`.
2. **Alembic Reset Stale `alembic_version` Bug Fixed in Live PG Harness ([`test_m8a_postgres_concurrency.py`](file:///C:/Projects/agentforge/tests/integration/test_m8a_postgres_concurrency.py)):** `Base.metadata.drop_all` did not drop `alembic_version`, which would cause `command.upgrade(cfg, "head")` to skip schema creation in Test 2/3 after Test 1 ran. Added explicit `DROP TABLE IF EXISTS alembic_version` plus table/index inspection assertions, persisted `Job`/`ProviderUsageLedger` row checks, `renew_lease` / `max_active_jobs` / `TaskNode` preservation checks, and job-isolated bus checks.
3. **`ReasonedChecker.check_contradictions` Self-Contradiction Gap Fixed ([`checkers.py`](file:///C:/Projects/agentforge/src/agentforge/verification/checkers.py), [`engine.py`](file:///C:/Projects/agentforge/src/agentforge/verification/engine.py), [`schemas.py`](file:///C:/Projects/agentforge/src/agentforge/verification/schemas.py)):** Restored detection of single-specialist mutually incompatible claims (`SELF_CONTRADICTION`) while distinguishing them cleanly from `CROSS_SPECIALIST` conflicts and preventing false positives on consistent quantitative derivations (`test_contradiction_checker_distinguishes_self_vs_cross_and_preserves_consistent` and live `gemini-3.5-flash-lite` M5 smoke check both passed).
4. **Local `asyncpg` `verify-full` / `verify-ca` Certificate Lookup Trap Fixed ([`storage/db.py`](file:///C:/Projects/agentforge/src/agentforge/storage/db.py)):** Verified via `asyncpg.connect_utils._parse_connect_arguments`.
5. **PostgreSQL Harness `.env` Fallback & URI Password Redaction Added ([`config.py`](file:///C:/Projects/agentforge/src/agentforge/config.py), [`test_m8a_postgres_concurrency.py`](file:///C:/Projects/agentforge/tests/integration/test_m8a_postgres_concurrency.py)):** Updated `_require_postgres_url()` to also read `Settings().test_postgres_url` (from gitignored `.env`, matching `AGENTFORGE_GEMINI_API_KEY`) while guarding against local `postgres` superuser/system DB resets, and added DB-URI credential masking in `redact_secrets`.
6. **Live M9 `pol_03` Empty Claim-Revision Crash Fixed Fail-Closed ([`verification/schemas.py`](file:///C:/Projects/agentforge/src/agentforge/verification/schemas.py), [`verification/engine.py`](file:///C:/Projects/agentforge/src/agentforge/verification/engine.py)):** Live Gemini run `pol_03` returned `revised_claim_text=""` with `unable_to_verify_note` when declining to revise an unsupported claim, tripping `min_length=3` `ValidationError` and failing the job. Relaxed `ClaimRevisionDraft.revised_claim_text` default to `""`, caught malformed revision JSON in `_default_revise_claim`, and short-circuited blank revisions to terminal `UNVERIFIED`/`REMOVED` preserving `unable_to_verify_note`. `docs/EVALUATION_REPORT.md` & `docs/eval_live_results.json` were preserved unretouched to keep reported live metrics honest.
7. **`sealed_03` ASGI SQLite Isolation Fixed ([`evaluation/runner.py`](file:///C:/Projects/agentforge/src/agentforge/evaluation/runner.py)):** Assigned `sealed_03` Uvicorn ASGI app its own `sealed_03_mcp.db` SQLite database instead of sharing `sealed_probes.db`, preventing SQLite dual-engine `database is locked` errors on subsequent probe `sealed_04`.

---

## 4. Skipped Checks & Remaining Gates
- **Skipped Tests in Agent Subshell:** **`3` skipped** in `tests/integration/test_m8a_postgres_concurrency.py` (`0` executed by the agent because `AGENTFORGE_TEST_POSTGRES_URL` was only set in the user's separate PowerShell session and not in agent process env / `.env`); **User manually executed all `3` against local PostgreSQL 18 (`3 passed, 0 failed, 0 skipped in 5.82s`)**.
- **Live Gemini Tests Executed:** All `5` unit/integration live Gemini pytest checks **PASSED** plus the standalone live M9 `gemini-3.5-flash-lite` 15-prompt/5-domain benchmark, 16-claim calibration (`TP=8, FP=0, TN=8, FN=0`), and blind judge run (`docs/EVALUATION_REPORT.md`).
- **Remaining External / Manual Actions:** See [docs/SEED_SUBMISSION_CHECKLIST.md](file:///C:/Projects/agentforge/docs/SEED_SUBMISSION_CHECKLIST.md) and [NEXT_EXECUTION_PROMPT.md](file:///C:/Projects/agentforge/NEXT_EXECUTION_PROMPT.md) (M8A public `/mcp` hosting decision, manual `git commit`/`push`, share repository with `tech@seedglobaleducation.com`, slides/3-minute demo video/Google Form submission, and mandatory 30-minute mentor call).
