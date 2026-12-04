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

