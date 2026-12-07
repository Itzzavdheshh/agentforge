# AgentForge — Project Status

**Target Repository:** `C:\Projects\agentforge`  
**Track:** SEED Global Hackathon 2026 — *Chain of Command*  
**Active Phase Completed:** Local Pre-Deploy Complete (`M1`–`M7`, `M8A` Audits/Local PG, `M9` Eval & Calibration, `.github/workflows/ci.yml`, Same-Service Responsive `/dashboard` UI/API, and Corrected 5-Layer Hosting/Timeout Model Ready)  
**Next Pending Gate (Manual External Setup Required):** Commit/push manually to a new GitHub repo (Stage 2), provision zero-card Neon Free DB & test branch (`test_m8a_postgres_concurrency.py` Stage 3), deploy Render Free Docker Web Service (Stage 4), and verify public `/mcp` + `/dashboard` live (Stages 5–6).

---

## 1. Milestone Status Summary

| Milestone | Scope | Status | Quality Gate |
| :--- | :--- | :--- | :--- |
| **M1** | Env check, repo bootstrap, exact pins + lockfile, 5 records, verified `mcp==2.3.0` `/mcp` & `/health`, positive + negative HTTP tests | **COMPLETE** | **PASSED** (`ruff=0`, `mypy=0`, `pytest 17/17`, `Inspector CLI 3/3`) |
| **M2** | Durable SQLAlchemy 2.1.9 DB + Alembic `0001_initial_schema`, `BEGIN IMMEDIATE` global lock-row rolling 24h reservations, single-bucket `provider_usage_ledger`, conservative Gemini `google-genai==3.6.1` (`attempts=1`, `gemini-3.5-flash-lite` live verified), operator-only `EMERGENCY_STOP`, JSON logging | **COMPLETE** | **PASSED** (Offline/DB + live `test_live_gemini_smoke_if_configured`) |
| **M3** | `CapabilityRegistry`, SSRF-hardened `SafeHttpFetcher`, zero-TOCTOU DNS rebinding guard, `beautifulsoup4==4.15.0` HTML sanitizer, job-isolated `SourceStore` (SHA-256 + escaped untrusted framing), optional Tavily adapter, primitive AST math evaluator | **COMPLETE** | **PASSED** (`test_m3_math_and_registry.py` `21/21`, `test_m3_ssrf_and_sourcestore.py` `36/36`) |
| **M4** | `LeadPlanner` complexity triage + dynamic `SpecialistSpec` factory + bounded replanning, `SpecialistRunner` (`allowed_tools` + step caps), `TaskDAGOrchestrator` (`asyncio.Semaphore`, topological deps, cooperative cancellation, per-branch DB sessions) + Gemini `additionalProperties` schema adapter | **COMPLETE** | **PASSED** (`test_m4_orchestration_dag.py` `5/5` incl. live Gemini Lead triage/plan) |
| **M5** | Typed `PeerMessageBus`, per-job & pair loop caps, Lead `ADJUDICATION`, isolated 3-way verification (`SourcedChecker`, `ComputedChecker`, `ReasonedChecker` self vs cross-specialist contradiction audit), max-2 revision loop, `VERIFIED`/`UNVERIFIED`/`REMOVED` gating & `Claim`/`ClaimRevision`/`AgentMessage` persistence | **COMPLETE** | **PASSED** (`test_m5_messaging_and_verification.py` `5/5` incl. self-contradiction regression & live Gemini M5 verification) |
| **M6** | Stage-preserving `ResearchPipeline` (`PLANNING`/`EXECUTING`/`VERIFYING`/`SYNTHESIZING`), checkpointed `TaskDAGOrchestrator` & resumable `VerificationEngine`, `UNCERTAIN_OUTCOME` recovery + requeue, fail-closed `ReportSynthesizer` & `PARTIAL` reporting via `DurableWorker` | **COMPLETE** | **PASSED** (`test_m6_recovery_and_synthesis.py` `4/4` incl. live Gemini M6 pipeline) |
| **M7** | Background `BackgroundJobDispatcher`, parity `SingleAgentBaseline`, 6 public MCP tools (`run_task`, `get_task_status`, `get_task_result` 12-field contract, `get_task_trace`, `run_single_agent`, `compare_runs`), cross-job isolation, NAT-friendly sliding-window rate limits & trusted-proxy `X-Forwarded-For` defense | **COMPLETE** | **PASSED** (`ruff=0`, `mypy=0`, `105/105` passed incl. live Gemini `/mcp` E2E) |
| **M8A** | Strict ₹0/\$0 hosting & worker-safety audit (`HOSTING_AND_DEPLOYMENT.md`, `ADR-016`), `Render Free + Neon Free` zero-card blueprint (`render.yaml`), Neon `-pooler` `statement_cache_size=0`, `121 MB` RSS memory check, periodic `_dispatch_loop` orphan recovery (`runner.py`), caller budget caps (`mcp_server.py`), local PG 18 user run (`3/3`) & `11` M8A unit/lifecycle tests | **FINANCIAL GATE PASS (`₹0/\$0`) / RENDER FREE FUNCTIONAL GATE FAIL (`15m` spin-down; NOT DEPLOYED)** | **Financial: `PASS`** / **Functional (Render Free): `FAIL`**; `test_m8a_deployment_readiness.py` (`6/6`), `test_m8a_worker_lifecycle_and_free_tier.py` (`5/5`), User manual PG 18 `3/3` (`5.82s`) |
| **M8B / Stage 6** | Same-service dark responsive `/dashboard` UI + CSRF/origin-hardened `/api/*` reusing `TaskApplicationService` (`Overview`, `Run a Task`, `Live Execution`, `Results`, `Execution Trace`, `Compare Runs`) + `.github/workflows/ci.yml` + Linux `requirements.lock` marker | **COMPLETE LOCALLY (Live Render Deploy Verification Pending)** | **PASSED** (`ruff=0`, `mypy 54 src / 74 total`, `test_dashboard_and_security.py` `2/2`, wheel statics `3/3`) |
| **M9** | OpenAI-compatible small-model adapter (`OpenAICompatibleProvider`), 15-prompt/5-domain blind eval + live `gemini-3.5-flash-lite` run (`12/15` vs `12/15`, `57` verified claims vs `0`, `6–4–5` blind judge), `16`-claim Reviewer FP/FN calibration (`0% FP / 0% FN`), `5` sealed probes (`5/5`), `pol_03` empty-revision fail-closed fix, `docs/EVALUATION_REPORT.md` & `docs/SEED_SUBMISSION_CHECKLIST.md` | **COMPLETE (Local Evaluation & Calibration); MANUAL SUBMISSION PENDING** | **PASSED** (`ruff=0`, `test_m9_evaluation_and_oss_provider.py` `5/5`, Live Gemini M9 Eval & `5/5` Sealed Probes) |

---

## 2. Verified Environment & Pinned Baseline (Pre-Deploy Closure)

- **Python Runtime:** `Python 3.12.10` (`C:\Users\itzza\AppData\Local\Programs\Python\Python312\python.exe`), `asyncpg==0.32.0` installed.
- **Static Checks & Agent Tests:** `ruff check .` (`0`), `mypy src/agentforge` (`0` across `54` source files), `mypy src tests` (`0` across `74` source files), `pytest -v` (`124 passed`, `0 failed`, `3 skipped` live PostgreSQL tests in agent subshell).
- **Local PostgreSQL 18.4 Verification (`agentforge_m8a_test` / `agentforge_test_role`):**
  - User ran `pytest -v tests/integration/test_m8a_postgres_concurrency.py` directly against isolated local PostgreSQL 18 (`127.0.0.1:5432`) and verified **`3 passed, 0 failed, 0 skipped, in 5.82 seconds`**:
    - `test_postgres_alembic_upgrade_downgrade_upgrade_cycle` — **PASSED**
    - `test_postgres_concurrent_budget_reservations_for_update_lock` — **PASSED**
    - `test_postgres_skip_locked_worker_claim_orphan_recovery_and_bus` — **PASSED**
  - Agent independent subshell could not re-run these 3 tests because `AGENTFORGE_TEST_POSTGRES_URL` remains process-local to the user's PowerShell session (`PROC_SET=False`, `SETTINGS_SET=False`).
- **Git & Secrets Isolation:** `git check-ignore -v .env .venv agentforge.db` passes; zero commits; zero stray `.db` files; zero DB credentials stored in tracked files; `redact_secrets` masks URI passwords; live Gemini verified via `.env` (`gemini-3.5-flash-lite`).

---

## 3. Objective Progress Metrics

- **Mandatory Milestone Gates Passed:** `8 / 9` local engineering milestones complete (`M1`–`M7`, `M8A` Audits & Local PG, `M9` Local Eval & Calibration; `M8A` local PostgreSQL 18 user manual `3/3` in `5.82s`; cloud Postgres + public HTTPS `/mcp` deploy decision & manual SEED submission remaining; `M8B` optional).
- **Part 10 Acceptance Criteria (`AC-01`..`AC-20`) Status:** `AC-01` (local MCP), `AC-02`, `AC-03`, `AC-04`, `AC-05`, `AC-06`, `AC-07`, `AC-08`, `AC-09`, `AC-10`, `AC-11`, `AC-12` (SQLite agent-verified + Local PostgreSQL user-verified `3/3`), `AC-13`, `AC-14`, `AC-15`, `AC-16` (live + deterministic M9 eval), `AC-18`, `AC-19` verified; `AC-17` (public HTTPS `/mcp` deploy) & `AC-20` (manual Git/Google Form/mentor call) checklist-ready & pending user execution.

---

## 4. Open Risks & Technical Debt (Current)

1. **Agent Independent Confirmation of PostgreSQL 18 Suite Skipped (`AGENTFORGE_TEST_POSTGRES_URL` Session-Local Only):** User confirmed `3 passed, 0 failed, 0 skipped in 5.82s`; Antigravity's child shells still saw `PROC_SET=False` and `SETTINGS_SET=False` (`3 skipped` on agent re-run).
2. **Render Free 15-Minute Spin-Down Blocks Disconnected Background Work (`ADR-016`):** Render Free supports Web Services only (zero free Background Workers) and stops containers (`SIGTERM`) after 15m without inbound traffic; sleeping containers cannot self-wake disconnected/long jobs (**Functional: `FAIL`** even though **Financial: `PASS`**).
3. **Unauthenticated Free Gemini `15 RPM` Quota Sharing Risk (DoS Only, `$0` Risk):** Live run confirmed `gemini-3.5-flash-lite` Free Tier quota at `15 RPM` (`GenerateRequestsPerMinutePerProjectPerModel-FreeTier`). Unauthenticated `/mcp` judge access + shared API key cannot block distributed callers from hitting `15 RPM` (`429`) or daily token exhaustion (tightened per-job overrides in `mcp_server.py`, zero fallback, `$0` cost cap intact).
4. **Cloud PostgreSQL & Public HTTPS `/mcp` Remaining (`AC-17`):** No cloud container or managed PostgreSQL deployed yet.
5. **Local Open-Weight Runtime Absent (`ollama` Not Installed) & Optional Tavily Key Unset:** `OpenAICompatibleProvider` HTTP wire/fences/429/502/timeout handling and simulated `Qwen2.5-7B` Team vs. Baseline uplift are test-verified (`test_m9_evaluation_and_oss_provider.py`), while no local Ollama runtime (`ollama=None`) or Tavily key was present for live local OSS/web execution (`$0` cost).
6. **Multi-Agent Overhead & Domain/Rubric Tradeoffs Surfaced Honestly in Live M9 Eval (`docs/EVALUATION_REPORT.md`):** Multi-agent coordination delivered `57` verified claims vs `0`, caught `8` flawed claims, won `3/3` vs `1/3` on `science` and `6–4–5` on blind pairwise judge, at ~`1.64x` token (`100,391` vs `61,236`) and ~`3.47x` mean latency (`52.07s` vs `14.99s`) overhead, losing on `pol_01`, `fin_02` (both missed strict rubric phrasing), and `pol_03` (live empty `ClaimRevisionDraft` crash diagnosed and fixed cleanly afterward in `verification/schemas.py` & `verification/engine.py`).
7. **Manual SEED Submission Actions Pending (`AC-20`):** Git commit/push, repo share with `tech@seedglobaleducation.com`, slides/3-minute demo video/Google Form upload, and 30-minute mentor call.
