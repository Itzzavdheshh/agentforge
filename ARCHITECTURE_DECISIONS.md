# AgentForge — Architecture Decisions Record (ADR)

---

## ADR-001: Python 3.12.10 Runtime, Exact Dependency Pinning & Lockfile Strategy (Milestone 1)
- **Status:** Accepted (Verified in M1)
- **Context:** The local environment provides `Python 3.12.10` (`C:\Users\itzza\AppData\Local\Programs\Python\Python312\python.exe`), `pip 26.3`, and `venv`, while `uv` is not installed globally.
- **Decision:** Create `.venv` explicitly from Python `3.12.10`, resolve compatible Milestone 1 packages without pre-guessing versions, pin exact `==` versions in `pyproject.toml`, and lock all transitive dependencies in `requirements.lock` via `pip freeze`.
- **Verified Versions:** `fastapi==0.165.0`, `uvicorn==0.55.0`, `mcp==2.3.0`, `pydantic==2.14.4`, `pydantic-settings==2.16.3`, `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `httpx==0.29.0`, `ruff==0.17.6`, `mypy==2.4.1`.
- **Consequences:** Fully reproducible Milestone 1 builds on Python 3.12.x without installing global package managers.

---

## ADR-002: Installed `mcp==2.3.0` (`MCPServer`) Streamable HTTP Lifecycle, `/mcp` Mount & Defense-in-Depth Security (Milestone 1)
- **Status:** Accepted (Verified in M1)
- **Inspected SDK Facts (`C:\Projects\agentforge\.venv\Lib\site-packages\mcp\`):**
  1. In official `mcp==2.3.0`, `mcp.server.fastmcp` raises `ModuleNotFoundError`; the high-level server class is `MCPServer` (`from mcp.server.mcpserver import MCPServer`).
  2. `mcp_server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, transport_security=..., max_request_body_size=..., host=...)` returns a Starlette ASGI sub-app with `Route("/mcp", ...)` and initializes `StreamableHTTPSessionManager`.
  3. `StreamableHTTPSessionManager.run()` can only be called **once per instance**; therefore `create_app()` instantiates a fresh `MCPServer` per application instance and enters `mcp_server.session_manager.run()` inside FastAPI's `lifespan`.
  4. FastAPI is configured with `redirect_slashes=False` and mounts the protected MCP Starlette sub-app at `"/"` *after* `@app.get("/health")`, so `POST /mcp` reaches `Route("/mcp")` directly without triggering Starlette `307 Temporary Redirect` responses on `/mcp`.
- **Security Findings & Defense-in-Depth Mitigation:**
  - Inspecting `mcp/server/transport_security.py` revealed that `TransportSecurityMiddleware._validate_host()` and `_validate_origin()` evaluate wildcard-port patterns (`host:*`) using `str.startswith(base_host + ":")`. That prefix check would allow crafted suffix-spoofed headers such as `Host: 127.0.0.1:8000.evil.com` or `Origin: http://localhost:8000.evil.com`!
  - **Decision:** Keep the SDK's `TransportSecuritySettings(enable_dns_rebinding_protection=True, ...)` enabled **and** wrap `/mcp` in `StrictHostOriginMiddleware` (`src/agentforge/http_security.py`), which strictly parses host/port and origin URI authority, rejects duplicate `Host` or `Origin` headers, rejects `Origin: null`, and returns `421` (bad `Host`) or `403` (bad `Origin`).
- **Consequences:** Legitimate Streamable HTTP clients (`mcp.Client` in both `legacy` and `2026-07-28` `auto` modes, plus `@modelcontextprotocol/inspector --cli`) operate with zero `307`/auth errors, while spoofed `Host`/`Origin` and oversized (> `max_request_body_bytes`) requests are strictly rejected (`421`/`403`/`413`).

---

## ADR-003: No Deprecated MCP Sampling; Server-Managed Modular `LLMProvider` Starting with Google Gemini
- **Status:** Accepted
- **Context:** Inspecting `mcp==2.3.0` (`mcp/client/client.py` and `mcp/server/_streamable_http_modern.py`) confirms protocol `2026-07-28` removes server-to-client push channels on single-exchange HTTP and marks client sampling/logging deprecated (`SEP-2577`). Furthermore, asynchronous `job_id` tools return before background agents finish.
- **Decision:** Do not build features around MCP Sampling. Route model inference through a server-side `LLMProvider` abstraction starting solely with **Google Gemini (Google AI Studio)** in Milestone 2, keeping the interface modular for future open-weight adapters (Milestone 9).

---

## ADR-004: Defer Hosting Decisions & General Code Execution; Local-First Development
- **Status:** Accepted
- **Context:** Premature hosting optimization or unsafe in-process Python execution would compromise Milestone delivery and host security.
- **Decision:**
  1. Develop and verify Milestones 1–7 locally on `127.0.0.1` with deployment-compatible 12-factor config and SQLAlchemy persistence. Defer hosting investigation, pricing/sleep analysis, and public HTTPS deployment (`M8A`) until Gate 7 passes, requiring explicit user approval before deploying or purchasing anything.
  2. Never execute arbitrary model-generated Python inside the main app process (`env={}`, `rlimit`, and temp directories do not form a complete sandbox). Use deterministic primitive-only math evaluation in Milestone 3 and defer general code execution unless a genuinely OS-isolated boundary is justified later.

---

## ADR-005: CSPRNG Job Isolation, Operator-Only `EMERGENCY_STOP` & Public Abuse Controls
- **Status:** Accepted (Implemented across M2, M7)
- **Decision:**
  - Generate 192-bit CSPRNG `job_id`s (`secrets.token_urlsafe(24)`) treated as bearer capability tokens, enforcing strict per-job SQL scoping with no global `list_jobs` or `reset_demo_data` tools.
  - Protect unauthenticated judge `/mcp` access via request/prompt size caps, bounded queues, NAT-friendly per-IP rate limits, trusted-proxy IP parsing, and daily spending caps.
  - **`EMERGENCY_STOP` Isolation:** `EMERGENCY_STOP` may **only** be enabled or cleared through a **private operator-controlled mechanism** (startup environment variable `AGENTFORGE_EMERGENCY_STOP`, a private local CLI/DB operator command, or an internal admin endpoint authenticated by a separate operator token and disabled when unset). It must **never** be mutable through `/mcp` or any unauthenticated public endpoint.

---

## ADR-006: Atomic Rolling 24h Budget Reservations, Global Lock Row, Complete Usage Ledger & Conservative Retry Semantics
- **Status:** Accepted (Implemented & Verified in M2)
- **Context:** Merely wrapping a `SUM` query and `INSERT` inside a standard read-committed transaction does not guarantee cross-worker budget atomicity. Concurrent workers must serialize against a persistent global budget lock and per-job row locks, rolling 24h usage must derive directly from an auditable single-bucket ledger, unresolved `PENDING_DISPATCH` entries must keep counting even after 24h until resolved, and unknown/uncertain provider calls must never auto-retry.
- **Decision:**
  1. **Persistent Global Budget-Lock Row & Per-Job Serialization:**
     - Maintain a singleton global lock row (`runtime_state.id = 'global_24h_budget'`), seeded in Alembic revision `0001_initial_schema` and `ensure_runtime_rows()`.
     - **PostgreSQL:** Acquire `SELECT ... FROM runtime_state WHERE id = 'global_24h_budget' FOR UPDATE` **and** `SELECT ... FROM jobs WHERE id = :job_id FOR UPDATE` (consistent lock ordering: global lock → job row) *before* summing rolling ledger usage or inserting any reservation.
     - **SQLite:** Execute reservations and settlements inside explicit write-serialized `BEGIN IMMEDIATE` transactions (`sqlite_immediate` execution option + SQLAlchemy `begin` event hook with `isolation_level = None`) protecting both global and per-job budgets.
  2. **Complete `provider_usage_ledger` & Single-Bucket Accounting Invariant:**
     - Store `call_id`, `job_id`, `task_id`, `provider`, `model`, `request_hash`, `outcome`, `reserved_tokens`, `reserved_cost_usd`, `actual_tokens`, `actual_cost_usd`, `uncertain_tokens`, `uncertain_cost_usd`, `created_at`, and `completed_at`.
     - **Exactly-Once Bucket Invariant:** At every point in its lifecycle, each ledger row accounts for its exposure in **at most one** active bucket (`reserved` while `PENDING_DISPATCH`; `actual` when `SUCCEEDED`; `uncertain` when `TIMEOUT_UNCERTAIN` / `UNCERTAIN_OUTCOME`; `0` across all three buckets only when confirmed unbilled), enforced both in `BudgetReservationService` and DB-level `CHECK` constraints (`ck_ledger_single_active_bucket`, `ck_ledger_nonneg_tokens`, `ck_ledger_nonneg_cost`).
     - Rolling global 24h usage is derived **directly** from `provider_usage_ledger`'s explicit accounting columns (`SUM(reserved_tokens)`, `SUM(actual_tokens)`, `SUM(uncertain_tokens)` and USD equivalents), not solely from job counters. `provider_usage_ledger.job_id` intentionally avoids `ON DELETE CASCADE` so pruning expired jobs preserves active ledger rows.
  3. **Unresolved `PENDING_DISPATCH` Window Rule & Safe Pruning:**
     - The global budget sum includes every ledger row matching `outcome = 'PENDING_DISPATCH' OR created_at >= (utc_now - 24h)`. Only **resolved** rows (`outcome != 'PENDING_DISPATCH'`) older than 24 hours stop counting toward the rolling 24-hour budget.
     - TTL retention pruning (`RETENTION_HOURS`) must **never** delete any `PENDING_DISPATCH` row regardless of age, any job holding a `PENDING_DISPATCH` row (`~has_pending_call`), nor any resolved ledger row with `created_at >= utc_now - 24h` (`ledger_prune_cutoff = min(retention_cutoff, utc_now - 24h)`).
  4. **Verified Billing Semantics & Conservative Retry Rules (Never Assume Unbilled):**
     - Verified via official Google Gemini API billing specification & SDK inspection (`ADR-008`).
     - **`PRE_DISPATCH_FAILURE`:** Applied **only** when a failure is conclusively known to have occurred locally *before* provider dispatch (`PreDispatchLocalError`, Pydantic `ValidationError`, or local `ConnectError`/`gaierror`/`ConnectionRefusedError` before socket open). Connect failures allow bounded retry with exponential backoff + jitter.
     - **`RATE_LIMITED` / `CONFIRMED_PROVIDER_FAILURE`:** Treated as unbilled and released (`0` across all buckets) **only** for verified-unbilled API error payloads (`429` `RESOURCE_EXHAUSTED`, `500`/`503`, `400`/`404`, `401`/`402`/`403`). Retry **strictly** `429` (honoring `Retry-After`) and transient `500`/`503`; never retry `400`/`401`/`402`/`403`/`404`.
     - **Unknown Billing / Possible Wire Dispatch (`TIMEOUT_UNCERTAIN` / `UNCERTAIN_OUTCOME`):** Any `408`/`502`/`504`/unknown HTTP code, timeout (`TimeoutError`, `httpx.TimeoutException`, `httpx2.TimeoutException`), mid-flight socket drop (`RemoteProtocolError`), or crash between external HTTP 200 and DB commit transitions immediately to `UNCERTAIN_OUTCOME`/`TIMEOUT_UNCERTAIN`, moves reserved tokens/cost into `uncertain_tokens`/`uncertain_cost_usd`, and is **NEVER automatically retried**.

---

## ADR-007: SQLite WAL vs. PostgreSQL Concurrency Boundaries & Deployment Readiness Gate
- **Status:** Accepted (Implemented Locally for M2; Postgres Gate Scheduled for M8A)
- **Context:** Local development uses SQLite WAL (`aiosqlite==0.22.1`), whereas public cloud deployment targets PostgreSQL (`asyncpg`). Their locking and concurrency models differ fundamentally: SQLite serializes writes across a single database file (`BEGIN IMMEDIATE`) and does not support `SELECT ... FOR UPDATE SKIP LOCKED`, whereas PostgreSQL executes true MVCC concurrent multi-writer transactions using row locks (`FOR UPDATE` / `SKIP LOCKED`).
- **Decision:**
  - Use dialect-compatible SQLAlchemy `2.1.9` repositories with dialect-specific atomic claim/reservation strategies (SQLite atomic conditional `UPDATE` / `BEGIN IMMEDIATE` locally; PostgreSQL `SELECT ... FOR UPDATE SKIP LOCKED` + `SELECT ... FOR UPDATE` global -> job row lock order for Postgres, verified at SQL compilation level in unit tests).
  - **Non-Overclaiming Rule:** Passing concurrency/race tests on local SQLite WAL **does not establish PostgreSQL concurrency correctness**.
  - **Mandatory Deployment-Readiness Requirement (`M8A`):** Before public cloud deployment on PostgreSQL, execute a dedicated PostgreSQL concurrency & budget-reservation integration suite against a real PostgreSQL instance.

---

## ADR-008: Google Gemini SDK (`google-genai==3.6.1`) Timeout Milliseconds & Disabling Hidden SDK Retries (Milestone 2)
- **Status:** Accepted (Verified via Installed SDK Inspection in M2)
- **Inspected SDK & Billing Facts (`C:\Projects\agentforge\.venv\Lib\site-packages\google\genai\`):**
  1. In official `google-genai==3.6.1`, `HttpOptions.timeout` is interpreted in **milliseconds** (`1000` ms = `1` s), not seconds.
  2. By default (`google/genai/_api_client.py`), `_RETRY_ATTEMPTS = 5` retries HTTP `408, 429, 500, 502, 503, 504` and `TimeoutException` silently inside the SDK (`tenacity`), bypassing AgentForge's ledgered `PENDING_DISPATCH` accounting and violating the rule against auto-retrying uncertain timeouts / `502` / `504` responses.
  3. Furthermore, `google-genai==3.6.1` internally uses both `httpx` and `httpx2` transport exceptions.
  4. Per official Google Gemini API billing documentation, only successful `200 OK` generations incur token billing (`400`, `401`, `402`, `403`, `404`, `429`, `500`, `503` API error payloads are unbilled), whereas intermediary proxy/gateway timeouts (`408`, `502`, `504`) and socket resets remain billing-ambiguous.
- **Decision:**
  - Configure `GeminiProvider._get_client()` with explicit `genai_types.HttpOptions(timeout=timeout_ms, retry_options=genai_types.HttpRetryOptions(attempts=1))` so SDK hidden retries are disabled and every attempt passes explicitly through `BudgetReservationService.reserve_call()` and `provider_usage_ledger`.
  - Match exception classification across both `httpx` and `httpx2` exceptions, catching `Exception` (not `BaseException`) in the ledger retry loop so simulated/process crashes leave `PENDING_DISPATCH` in the DB for stage-preserving `recover_orphaned_jobs()`.
- **Consequences:** Verified zero hidden retries (`HttpRetryOptions(attempts=1)`), accurate millisecond timeout conversion, and auditable 1-to-1 correspondence between physical HTTP attempts and `provider_usage_ledger` rows.
- **Live AI Studio Verification Update (Nov 30, 2026):** Live probe revealed `gemini-2.5-flash` and `gemini-2.5-flash-lite` return `404 NOT_FOUND` ("no longer available to new users") — verified handled as unbilled `CLIENT_INVALID` with `0` retries — while `gemini-3.8-flash` / `3.6-flash` / `3.5-flash` returned transient `503 UNAVAILABLE` spikes (retried cleanly per policy) and `gemini-3.5-flash-lite` responded `200 OK` with schema-validated JSON output (`1844 ms`, `31` tokens). `Settings.gemini_model` defaults to `"gemini-3.5-flash-lite"` for reliable live execution while allowing `AGENTFORGE_GEMINI_MODEL` override (e.g. `gemini-3.8-flash`).

---

## ADR-009: Zero-TOCTOU Pinned-IP SSRF Defense, Untrusted Source Framing & AST-Only Math Evaluation (Milestone 3)
- **Status:** Accepted (Verified in M3)
- **Inspected Transport Behavior (`httpcore==1.0.9`, `httpx==0.29.0`, Python 3.12 `ipaddress`):**
  1. In Python `3.12.10` `ipaddress`, CGNAT `100.64.0.1` has `is_global == False` AND `is_private == False`, while IPv4-mapped `::ffff:93.184.216.34` has `is_global == True` and non-canonical `socket.inet_aton()` accepts decimal/octal/hex/short IPv4 forms (`2130706433`, `0x7f000001`, `0177.0.0.1`, `127.1`).
  2. `httpcore.AsyncConnectionPool` accepts an explicit `AsyncNetworkBackend` (`SSRFSafeNetworkBackend`), allowing TCP sockets to connect physically to verified IP literals (`delegate.connect_tcp(target_ip, port)`) while `httpcore` preserves original hostnames for HTTP `Host` headers and TLS SNI.
- **Decision:**
  1. **SSRF & DNS-Rebinding Guard (`src/agentforge/retrieval/ssrf.py`):** Block all non-HTTP(S) schemes, URL credentials, internal/metadata suffixes, non-canonical obfuscated IPv4 aliases, CGNAT/reserved/private/loopback/link-local CIDRs, zone-scoped IPv6, IPv4-mapped IPv6, and tunnel prefixes (`2002::/16`, `2001::/32`). Re-run DNS/IP verification inside `SSRFSafeNetworkBackend.connect_tcp()` and connect physically to the validated IP with `trust_env=False`, manual hop-by-hop redirect re-validation (`<= 3`), content-type allowlisting, streamed byte limit (`512 KiB`), and total request timeout (`15s`).
  2. **Untrusted Data Boundary & Job Isolation (`store.py`, `web.py`):** Parse HTML via `beautifulsoup4==4.15.0` removing scripts, styles, comments, and `hidden`/`display:none`/`visibility:hidden` DOM elements; SHA-256 hash cleaned text; neutralize escaped breakout tags (`sanitize_untrusted_text`); scope all reads/writes strictly by `job_id`.
  3. **Primitive-Only Math Evaluator (`math_eval.py`):** Evaluate strictly whitelisted AST nodes over finite 64-bit numeric `int | float` primitives with bounded AST node/depth/exponent/magnitude limits, strictly rejecting attributes, subscripts, lambdas, comprehensions, imports, and `eval`/`exec`.
- **Consequences:** Closes TOCTOU DNS-rebinding, redirect-to-metadata, HTML hidden prompt-injection, delimiter-breakout, cross-job source leakage, and arbitrary Python execution vectors.

---

## ADR-010: Gemini Developer API Schema Compatibility, Session-Per-Branch DAG Parallelism & Edge-Rewiring Replanning (Milestone 4)
- **Status:** Accepted (Verified Live & Offline in M4)
- **Inspected Behavior (`google-genai==3.6.1`, SQLAlchemy AsyncSession concurrency, M4 live test):**
  1. Pydantic v2 `ConfigDict(extra="forbid")` emits `"additionalProperties": false` in `.model_json_schema()`, which `google-genai`'s `t_schema()` forwards into `generation_config.response_schema` and Google Gemini Developer API `v1` rejects with `400 INVALID_ARGUMENT: Unknown name "additional_properties"`.
  2. Sharing one SQLAlchemy `AsyncSession` concurrently across parallel asyncio specialist tasks causes session state corruption / concurrency errors, whereas opening one short-lived session per operation/branch with microsecond write commits preserves genuine async concurrency even on SQLite WAL.
- **Decision:**
  1. **Schema Strip on Wire + Strict Validate on Return (`llm/gemini.py`):** Preserve `ConfigDict(extra="forbid")` on all Python domain models (`schemas.py`, `lead.py`), strip `additionalProperties`/`additional_properties` when serializing `response_schema` for Gemini Developer API, and strictly enforce `response_schema.model_validate_json(...)` upon response receipt. Avoid untyped `dict[str, Any]` inside LLM output schemas (`tool_arguments_json: str`).
  2. **Job-Scoped Node IDs & Per-Branch Sessions (`orchestration/`):** Prefix persisted `TaskNode.id` with `f"{job_id[:24]}_{node_id}"` (`<= 57` chars) so parallel jobs never collide on primary keys, and allocate a dedicated `AsyncSession` per concurrent branch task in `TaskDAGOrchestrator` under `asyncio.Semaphore(max_concurrent_specialists)`.
  3. **Edge-Rewiring Replanning & Responsive Cancellation (`dag.py`, `lead.py`):** `_ReplanPatchResponse` emits `handoff_node_id` cleanly so downstream pending nodes have `depends_on` rewired from failed branch IDs to recovery leaf IDs, while `asyncio.wait` listens simultaneously to running branches and external `cancel_event.wait()`.
- **Consequences:** Verified both offline mocked orchestration (parallelism overlap, semaphore caps, cycle/tool rejection, replanning, cooperative cancellation, budget abort) and live Google AI Studio `gemini-3.5-flash-lite` Lead triage + planning (`93 passed`, `0` skipped).

---

## ADR-011: Isolated 3-Way Claim Verification, Deterministic Fail-Closed Pre-Checks & `PeerMessageBus` Loop Adjudication (Milestone 5)
- **Status:** Accepted (Verified Live & Offline in M5)
- **Context & Live Review Findings:**
  1. Verifying specialist claims against their own producing agent's summary or chain-of-thought creates circular self-confirmation; additionally, cross-job `source_id` citations must fail closed before reaching any LLM prompt so unauthorized source bodies cannot leak across jobs.
  2. Live Gemini M5 verification (`test_live_gemini_verification_smoke_if_configured`) surfaced two real LLM verification subtleties: (a) running `ReasonedChecker.check_contradictions` over `UNVERIFIED` claims allowed an already-rejected hallucinated claim (`9999 kWh`) to contradict and downgrade an independently grounded `VERIFIED` claim (`2250 kWh`), and (b) compact models occasionally populated `conflicts` entries with consistency explanations (`"...consistent and do not contradict"`), creating false-positive downgrades when no boolean `is_contradiction` discriminator existed.
  3. SQLAlchemy `AsyncSession` (`autobegin=True`) starts an implicit transaction on `SELECT` calls (`read_framed_source`, `list_messages`), which triggers `RuntimeError` if the same session subsequently enters `begin_write_transaction` (`BEGIN IMMEDIATE` on SQLite).
- **Decision:**
  1. **Isolated 3-Way Checkers (`src/agentforge/verification/checkers.py`):** Run `SourcedChecker`, `ComputedChecker`, and `ReasonedChecker` in clean per-check sessions using only the claim text/type, job-scoped `<untrusted_source>` blocks (`SourceStore`), deterministic AST replay (`evaluate_math_expression` + `does_claim_text_match_computed_value`), and verified non-removed peer claim strings — never specialist scratchpads or reasoning traces.
  2. **Deterministic Fail-Closed Gates & Max-2 Revisions (`engine.py`):** Any missing/unauthorized `source_id` or deterministic AST math error (`deterministic_check_passed=False`) fails without trusting LLM leniency and resolves strictly to `ClaimStatus.REMOVED` if unfixed after `max_claim_revisions` (`2`), while exhausted `NEEDS_REVISION`/`UNVERIFIED` claims resolve to `ClaimStatus.UNVERIFIED` (never `VERIFIED`).
  3. **Verified-Only & Discriminated Contradiction Sweep (`engine.py`, `schemas.py`, `checkers.py`):** Run cross-claim contradiction detection only over `ClaimStatus.VERIFIED` claims, require `CrossClaimConflictItem.is_contradiction: bool = True` filtering out non-contradictory explanations, and guard against invalid or self-referential IDs (`a_rec.claim_id == b_rec.claim_id`), downgrading mutually contradicting `VERIFIED` claims to `ClaimStatus.UNVERIFIED` with `ClaimRevision`, `CLAIM_CONFLICT_DETECTED`, and `Lead` `ADJUDICATION`.
  4. **Transaction Hygiene & Loop-Capped `PeerMessageBus` (`message_bus.py`):** Enforce `max_messages_per_job`, `max_pair_exchanges`, and repeated-sender caps with SQL-level `job_id` scoping (`FOR UPDATE` / `BEGIN IMMEDIATE`) and auto-escalation to `Lead` `ADJUDICATION`; roll back clean read-only `autobegin` transactions before subsequent `begin_write_transaction` writes.
- **Consequences:** Verified offline (adversarial 4-fault suite, loop adjudication, max-2 revision terminal gating) and live via Google AI Studio `gemini-3.5-flash-lite` (`97 passed`, `0` failed, `0` skipped).

---

## ADR-012: Checkpoint-Resumable Multi-Stage `ResearchPipeline`, Orphan Requeue Discrimination & Fail-Closed `PARTIAL` Synthesis (Milestone 6)
- **Status:** Accepted (Verified Live & Offline in M6)
- **Context & Design Constraints:**
  1. Extending `Job`/`TaskNode` persistence with extra columns mid-stream would require disruptive Alembic migrations across existing baselines, whereas `Job.final_answer`, `Job.missing_gaps_json`, `TaskNode.spec_json`, `Claim`/`ClaimRevision`, and `JobEvent.metadata_json` already exist in `0001_initial_schema` with strict `job_id` ownership.
  2. In Milestone 2 (`test_worker_crash_matrix_and_post_response_uncertain_recovery`), calling `recover_orphaned_jobs()` on an uncheckpointed `EXECUTING` job with `completed_nodes == 1` expects `JobStatus.INTERRUPTED`, whereas M6 checkpointed jobs crashing mid-`EXECUTING`/`VERIFYING`/`SYNTHESIZING` must requeue cleanly (`QUEUED`) up to `max_job_recovery_attempts` after settling `PENDING_DISPATCH -> UNCERTAIN_OUTCOME`.
  3. Rolling back a read-only SQLAlchemy transaction before reading ORM attributes triggers `DetachedInstanceError` unless DTOs are materialized first inside the active session (`synthesizer.py`).
- **Decision:**
  1. **Schema-Stable Stage Checkpoints (`orchestration/checkpoints.py`, `dag.py`, `verification/engine.py`):** Persist `PIPELINE_PLAN_CHECKPOINT`, `PIPELINE_VERIFICATION_CHECKPOINT`, and `PIPELINE_SYNTHESIS_CHECKPOINT` events in `JobEvent` (re-saved upon DAG replanning), store sanitized `SpecialistOutput` snapshots inside `TaskNode.spec_json["completed_output"]`, and store `"original_claim_text"` in `Claim.support_payload_json` so `VerificationEngine` skips finalized `VERIFIED`/`UNVERIFIED`/`REMOVED` claims on resume and reuses interrupted `PENDING` claims without duplicating rows.
  2. **Backwards-Compatible Checkpoint Requeue (`jobs/queue.py`, `jobs/worker.py`):** In `recover_orphaned_jobs()`, always settle orphaned `PENDING_DISPATCH` rows -> `UNCERTAIN_OUTCOME` and sync budget counters; requeue (`ORPHAN_RECOVERY_REQUEUED`) when `attempt_count < max_job_recovery_attempts` and either `(status in (CLAIMED, PLANNING) and completed_nodes == 0)`, `resume_checkpointed=True`, or a `PIPELINE_PLAN_CHECKPOINT` exists — preserving M2's `INTERRUPTED` invariant for uncheckpointed M2 rows — while exposing `requeue_interrupted_job()` and structured `WorkerExecutionResult` (`COMPLETED` / `PARTIAL`) in `DurableWorker`.
  3. **Fail-Closed `ReportSynthesizer` & End-to-End `ResearchPipeline` (`orchestration/synthesizer.py`, `pipeline.py`):** Supply ONLY `ClaimStatus.VERIFIED` findings, job-scoped `EvidenceSourceRef`s, and explicit `missing_gaps` / `unverified_claims` / `removed_claims_count` to `ReportSynthesizer`; exclude `REMOVED` claims completely; emit `JobStatus.PARTIAL` on branch failures/cancellations/evidence gaps/all-unverified verification or final-synthesis budget fallback instead of discarding completed verified work.
- **Consequences:** Verified end-to-end `PLANNING -> EXECUTING -> VERIFYING -> SYNTHESIZING`, partial branch failure -> `JobStatus.PARTIAL`, mid-stage crash resumption (`EXECUTING` + `VERIFYING` crashes with `PENDING_DISPATCH -> UNCERTAIN_OUTCOME` accounting and zero duplicate stage/branch/finalized-claim execution), and live Gemini `gemini-3.5-flash-lite` pipeline completion (`101 passed`, `0` failed, `0` skipped).

---

## ADR-013: Unauthenticated Public MCP Task Contract, Strict Uvicorn Proxy-Header Ordering, NAT Rate Limiting & `SingleAgentBaseline` Parity (Milestone 7)
- **Status:** Accepted (Verified Live & Offline in M7)
- **Context & Live Testing Finding:**
  1. `uvicorn.Config` defaults to `proxy_headers=True` with `forwarded_allow_ips="127.0.0.1"`. During live localhost HTTP rate-limit testing (`test_nat_friendly_rate_limiting_and_xff_spoof_resistance`), Uvicorn's built-in proxy handler mutated `scope["client"]` to attacker-supplied `X-Forwarded-For` values *before* ASGI middleware ran, allowing an attacker to spoof buckets on localhost connections unless Uvicorn runs with `proxy_headers=False` (or exact `--forwarded-allow-ips`).
  2. External/judge MCP clients (`mcp==2.3.0`) connect unauthenticated to `/mcp`, requiring non-blocking `< 2.0s` enqueue responses, strict 12-field verified outputs, opaque error messages on invalid/cross-job `job_id`s, zero exposure of operator `EMERGENCY_STOP` mutations, and NAT-tolerant burst limits (`rate_limit_requests_per_window=120`).
- **Decision:**
  1. **Zero-Dependency Bounded Sliding-Window Rate Limiter & Middleware Ordering (`security/ratelimit.py`, `main.py`):** Stack `StrictHostOriginMiddleware` (`421`/`403`) OUTSIDE `RateLimitMiddleware` (`429 Retry-After`) OUTSIDE `mcp_starlette_app` (`413`), keeping `/health` and `/ready` outside `/mcp` throttling. `extract_client_ip` strictly ignores `X-Forwarded-For` unless direct peer IP belongs to configured `trusted_proxy_ips`, while direct Uvicorn runs must pass `--no-proxy-headers` (`proxy_headers=False`).
  2. **Asynchronous Background Dispatcher (`jobs/runner.py`):** Run startup `recover_orphaned_jobs()` in FastAPI `lifespan`, execute queued jobs concurrently up to `max_active_jobs` via `DurableWorker` + wake-event signaling (`notify_new_job()`), and route cleanly between `ResearchPipeline` (`mode="multi_agent"`) and `SingleAgentBaseline` (`mode="single_agent"`).
  3. **Strict 12-Field MCP Contract & Fair Parity (`mcp_server.py`, `mcp_schemas.py`, `orchestration/baseline.py`):** Expose `run_task`, `get_task_status`, `get_task_result` (exact 12-field `TaskResultContract`), `get_task_trace`, `run_single_agent`, and `compare_runs`. Validate `job_id` (`^[A-Za-z0-9_-]{8,64}$`), sanitize every returned string via `redact_secrets` / `sanitize_json_payload`, persist `SingleAgentBaseline` claims honestly as `UNVERIFIED` on identical tools/budget without multi-agent decomposition or 3-way verification, and enforce identical opaque not-found errors for invalid or cross-job IDs.
- **Consequences:** Verified via real Python `mcp` `Client` roundtrip (`< 2.0s` `run_task`, 12-field verification, `SingleAgentBaseline` & `compare_runs`, cross-job & `EMERGENCY_STOP` boundaries, XFF spoof resistance + trusted-proxy NAT isolation) and live Google AI Studio `gemini-3.5-flash-lite` end-to-end `/mcp` execution (`105 passed`, `0` failed, `0` skipped).

---

## ADR-014: Async PostgreSQL URL/TLS Normalization, Atomic `runtime_state` Seeding, and Fail-Closed Production Validation (M8A)
- **Date:** 2026-12-02
- **Status:** Accepted (Code, Packaging & User Local PostgreSQL 18 `3/3` Verified; Agent Subshell Re-Run & Cloud Deploy Pending)
- **Context:** Deploying AgentForge on managed PostgreSQL (Neon, Cloud SQL, Railway, Fly Postgres) exposed two `asyncpg==0.32.0` failure modes and a startup race: (1) managed provider URLs use `postgres://` / `postgresql://` schemes and `?sslmode=...&channel_binding=require`, whereas `asyncpg` treats unrecognized query parameters as PostgreSQL server GUCs and raises `ClientConfigurationError` on `ssl="verify-full"` / `ssl="verify-ca"` when `~/.postgresql/root.crt` is absent in slim containers; (2) naive `runtime_state` seed inserts race if two workers or hooks initialize simultaneously; (3) accidental deployment with wildcard `allowed_hosts=["*"]` or `allowed_origins=["*"]` would silently defeat DNS rebinding / CORS origin checks.
- **Decision:**
  1. **Driver & TLS Translation (`storage/db.py` & `alembic/env.py`):** Pinned `asyncpg==0.32.0` and added `prepare_database_url_and_connect_args()` rewriting `postgres://`, `postgresql://`, and `postgresql+psycopg2://` to `postgresql+asyncpg://`, stripping `channel_binding`, mapping `sslmode` (`disable` → `False`, `allow`/`prefer`/`require` → mode string or CA context, `verify-ca` → `SSLContext` with `check_hostname=False`, `verify-full` → `ssl=True` / `SSLContext(cafile=...)` using system CA store), and sizing PostgreSQL pooling (`pool_size=5`, `max_overflow=10`).
  2. **Atomic Singleton Seeding:** Updated `ensure_runtime_rows()` to use PostgreSQL `INSERT ... ON CONFLICT (id) DO NOTHING` (matching SQLite's `OR IGNORE`).
  3. **Fail-Closed Launcher (`src/agentforge/deployment.py`):** Enforces `validate_production_readiness()` before startup (rejecting empty/wildcard `allowed_hosts`, wildcard `allowed_origins`, or disabled DNS rebinding protection in `production`), emits explicit proxy-aligned Uvicorn CLI flags via `build_uvicorn_cli_args()`, runs `alembic upgrade head`, and launches Uvicorn cleanly inside non-root `Dockerfile`.
  4. **PostgreSQL MVCC Capacity Serialization (`jobs/queue.py`):** Under PostgreSQL `READ COMMITTED`, `claim_next_job` acquires `SELECT ... FROM runtime_state WHERE id = 'operator_controls' FOR UPDATE` before counting `ACTIVE_JOB_STATUSES` and running `FOR UPDATE SKIP LOCKED`, preventing concurrent workers from simultaneously breaching `max_active_jobs` while keeping no cycles with `global_24h_budget` -> `jobs` reservations.
  5. **Scoped Contradiction Detection (`verification/checkers.py`, `verification/engine.py`, `verification/schemas.py`):** Distinguishes `SELF_CONTRADICTION` (same specialist emitting mutually incompatible claims) from `CROSS_SPECIALIST` conflicts in prompts, `CrossClaimConflictItem.conflict_scope`, `Claim.support_payload_json`, and `CLAIM_CONFLICT_DETECTED` events, catching genuine single-specialist contradictions while preventing false positives on consistent quantitative steps/derived percentages.
  6. **DB-URI Password Redaction & Safe Isolated Test Resolution (`config.py`, `test_m8a_postgres_concurrency.py`):** `_SECRET_PATTERNS` masks embedded URI passwords (`://user:pass@`), and `_require_postgres_url()` reads `os.environ` or gitignored `.env` (`Settings().test_postgres_url`) while rejecting destructive test resets targeting local `postgres` superuser or system databases.
- **Consequences:** All `5` M8A deployment unit tests, dialect lock compilation tests, single- and cross-specialist contradiction regression tests, and live `gemini-3.5-flash-lite` M5 verification checks pass; the 3-test real PostgreSQL MVCC suite (`test_m8a_postgres_concurrency.py`) passed `3/3` (`5.82s`) in the user's manual PostgreSQL 18 shell against isolated `agentforge_m8a_test` (`agentforge_test_role`), while agent subshell re-runs skip (`3 skipped`) unless `AGENTFORGE_TEST_POSTGRES_URL` is added to `.env` or inherited env (`ADR-007`).

---

## ADR-015: Strict ₹0 / \$0 Hosting Architecture Selection — Render Free + Neon Free over Cloud Run (M8A Gate)
- **Date:** 2026-12-02
- **Status:** Accepted (Zero-Cost Feasibility Gate Complete; Cloud Deployment Pending Explicit Approval)
- **Context:** Under a strict zero-charge, no-paid-upgrade, no-unexpected-billing-risk mandate, revalidating official 2026 Google Cloud Run docs (`cloud.google.com/run/pricing`, `cloud.google.com/billing/docs/how-to/spend-cap`) established that Cloud Run **requires an active billing account + credit card**, has Spend Cap reporting latency that allows minor billable overages, excludes Artifact Registry (`>0.5 GB`) and non-North-America egress from Spend Caps, and throttles background `BackgroundJobDispatcher` tasks under request-based CPU billing. Meanwhile, Render Free Web Service (`render.com/docs/free`, `render.com/pricing`) + Neon Free PostgreSQL (`neon.com/pricing`) require **no credit card**, hard-suspend/reject on quota limits with zero possibility of charges, give 100-min streaming timeouts and 15m active post-request CPU without request-based CPU throttling, and comfortably fit AgentForge's measured `121.09 MB` Python RSS footprint inside Render Free's `512 MB` RAM limit.
- **Decision:**
  1. **Select `Render Free Web Service + Neon Free PostgreSQL`** as the strict zero-cost deployment candidate (`PASS` on ₹0/\$0 non-charging criteria; operational caveat: 15m idle spin-down + ~30–60s cold start, 5 GB/mo Hobby bandwidth). Reject Cloud Run (`CONDITIONAL`), Fly.io (`FAIL`), Koyeb (`FAIL`), HF Docker Spaces (`FAIL`), and Oracle Free (`CONDITIONAL`).
  2. **Harden `render.yaml` Strictly to Free Tier (`plan: free`):** Removed paid `plan: starter` and paid `databases: plan: basic-256mb`; set `PORT=10000`, `max_active_jobs=1`, `max_concurrent_specialists=2`, `worker_poll_interval_seconds=5.0` (eliminating 10 Hz empty-queue DB polling on `0.1` vCPU and Neon), and `AGENTFORGE_DATABASE_URL` (`sync: false`) for external Neon Free.
  3. **Support Neon PgBouncer `-pooler` & Auto-Suspend (`storage/db.py`):** Automatically configure `statement_cache_size=0` when hostname contains `-pooler.`/`pooler.` and `pool_recycle=240` for PostgreSQL engines.
- **Consequences:** Zero risk of cloud charges (`0` cards linked); automated test `test_render_blueprint_enforces_strict_zero_cost_free_tier` prevents accidental reintroduction of paid Render SKUs; no cloud deployment executed until user approves manual Neon/Render provisioning.

---

## ADR-016: Final Zero-Cost & Render Free Background-Worker Safety Audit + Periodic Orphan Recovery (M8A)
- **Date:** 2026-12-02
- **Status:** Accepted (Financial Verdict: `PASS` / Functional Verdict on Render Free: `FAIL` -> NOT deployment-ready for arbitrary disconnected tasks)
- **Context:** A focused safety audit evaluated (1) Gemini API Free Tier compliance (`gemini-3.5-flash-lite`), (2) `BackgroundJobDispatcher` / `DurableWorker` behavior under Render Free's official `15m` idle spin-down and no-free-worker rules (`render.com/docs/free`), and (3) public unauthenticated `/mcp` quota abuse vectors.
- **Audit Findings:**
  1. **Fast-Restart Orphan Stranding Defect (`jobs/runner.py`):** `BackgroundJobDispatcher` previously called `recover_orphaned_jobs()` ONLY once in `start()`. When a graceful `SIGTERM` or crash restarted faster than `worker_lease_seconds` (`30s`), leases were still active at `start()` and stranded in `EXECUTING` forever.
  2. **Render Free Functional Incompatibility (`BackgroundJobDispatcher`):** Render Free supports Web Services only (zero Background Workers) and sleeps containers (`SIGTERM` -> `0` CPU) after 15 minutes with no inbound traffic. Sleeping containers cannot self-wake queued/orphaned work, and `>= 2` interruptions trigger `max_job_recovery_attempts` -> `INTERRUPTED`.
  3. **Anonymous Per-Job Budget Override (`mcp_server.py`):** `run_task` and `run_single_agent` allowed anonymous callers to supply up to `500_000` tokens / `50.0` USD (`100%` / `10x` global 24h limits).
- **Decision:**
  1. **Dual Audit Verdict:** Record **Financial Verdict = `PASS`** (`$0` / `₹0`, zero paid Gemini grounding/URL-context/fallback, `429` ledger cleanup verified) and **Functional Verdict = `FAIL`** for Render Free deployment of disconnected/`>15m` workloads; do NOT mark Render Free deployment-ready or add keep-alive pingers.
  2. **Periodic Orphan Recovery (`jobs/runner.py`):** Run `recover_orphaned_jobs()` periodically inside `_dispatch_loop()` every `max(0.05, min(worker_lease_seconds / 2, 15.0))` seconds, waking worker slots immediately on requeued checkpoints.
  3. **Enforce Anonymous Per-Job Ceilings (`mcp_server.py`):** Reject caller-supplied `budget_tokens` > `min(default_job_budget_tokens, global_24h_budget_tokens)` or `budget_usd` > `min(default_job_budget_usd, global_24h_budget_usd)` before enqueue.
- **Consequences:** Verified cleanly via `5` new tests in `tests/integration/test_m8a_worker_lifecycle_and_free_tier.py` (fast restart recovery reusing `PIPELINE_PLAN_CHECKPOINT`, sleep halting + `INTERRUPTED` limit, uncheckpointed `single_agent` -> `INTERRUPTED`, `429` ledger cleanup + zero grounding tools, and caller budget cap enforcement).

---

## ADR-017: Pluggable OpenAI-Compatible Small-Model Adapter, Blind M9 Benchmark + FP/FN Calibration & Empty-Revision Fail-Closed Guard (M9)
- **Date:** 2026-12-02
- **Status:** Accepted (`OpenAICompatibleProvider`, Live `gemini-3.5-flash-lite` 15-Prompt/5-Domain Benchmark + 16-Claim FP/FN Calibration + 5 Sealed Probes Verified Locally)
- **Context:** Milestone 9 required: (1) testing whether AgentForge's dynamic coordination + isolated 3-way verification can also uplift smaller open-weight models (`Qwen2.5-7B`/`Llama-3-8B` class) via an optional OpenAI-compatible HTTP endpoint without weakening `GeminiProvider` as the primary backend; (2) executing a reproducible 15-prompt/5-domain cross-domain benchmark (`finance`, `systems`, `science`, `policy`, `adversarial`), blind `Team vs. Single-Agent` LLM judging, 16-claim Reviewer FP/FN calibration, and `5` sealed readiness probes under strict `₹0 / $0` Gemini Free Tier pacing (`15 RPM`); and (3) diagnosing any live failure uncovered during the full benchmark run.
- **Decision:**
  1. **Shared Ledger Runner & `OpenAICompatibleProvider` (`llm/ledger_runner.py`, `llm/openai_compatible.py`, `llm/__init__.py`):** Extracted provider-neutral ledger reservation/settlement (`run_ledgered_completion`), markdown JSON code-fence stripping (`extract_json_text`), and cost estimation (`estimate_cost_usd`) from `GeminiProvider`. Implemented `OpenAICompatibleProvider` targeting OpenAI-style `/chat/completions` endpoints with `classify_openai_http_exception` (`429`/`500`/`503` bounded retries; `400`/`401`/`402`/`403`/`404`/`422` non-retry; timeouts/`502`/`504` conservative `UNCERTAIN_OUTCOME` with zero auto-retry) while preserving `GeminiProvider` as default when `AGENTFORGE_LLM_PROVIDER` is unset (`"gemini"`).
  2. **Reproducible Offline & Live Evaluation Harness (`src/agentforge/evaluation/`):** Added versioned `dataset.py` (`agentforge-m9-eval-v1`, SHA-256 verified, 15 prompts + 5 sealed readiness probes), `calibration.py` (`16` golden claims across `SOURCED`, `COMPUTED`, `REASONED`, and `CONTRADICTION`), and `runner.py` (`PacedLLMProvider`, anonymized `Candidate X` / `Candidate Y` blind judge with provenance scrubbing, isolated eval/judge SQLite databases, and unretouched `docs/EVALUATION_REPORT.md` generation).
  3. **Empty Claim Revision Fail-Closed Guard (`verification/schemas.py`, `verification/engine.py`):** Live benchmark run `pol_03` uncovered a real failure mode where a specialist declining to revise an unsupported claim emitted `revised_claim_text=""` + `unable_to_verify_note`, triggering Pydantic `min_length=3` `ValidationError` and failing the job instead of marking the claim unverified. Relaxed `ClaimRevisionDraft.revised_claim_text` to `Field(default="", max_length=2000)`, caught malformed revision JSON in `_default_revise_claim`, and short-circuited blank (`< 3` chars) revisions directly to terminal `UNVERIFIED`/`REMOVED` status preserving `unable_to_verify_note` and unaffected sibling claims.
- **Consequences:** Live `gemini-3.5-flash-lite` M9 evaluation (`EVALUATION_REPORT.md`) recorded honest `12/15 (80.0%)` rubric pass parity with `57` verified claims vs `0`, `8` flawed claims removed, `6–4–5` blind judge advantage (`3/3` vs `1/3` on `science`), `0.00%` Reviewer FP / `0.00%` FN on `16` golden claims (`TP=8, FP=0, TN=8, FN=0`), and `5/5` sealed probes passed, at ~`1.64x` token and ~`3.47x` latency overhead; `pol_03` blank-revision regression prevented via `test_blank_claim_revision_draft_fails_closed_without_crashing_job`. `EVALUATION_REPORT.md` & `eval_live_results.json` remain unretouched historical records of the live Gemini run.

---

## ADR-018: Same-Service Responsive Dashboard, Shared `TaskApplicationService`, Linux `requirements.lock` Marker & Zero-Cron CI
- **Date:** 2026-12-02
- **Status:** Accepted (Locally Verified & Initial Render/Neon Deployment Live at `https://agentforge-q7sc.onrender.com` on commit `991c93e`)
- **Context:** Providing a public hackathon demonstration UI alongside `/mcp` under strict `₹0 / $0` constraints without introducing separate frontend hosting, CORS exposure, duplicate verification logic, cross-tenant job enumeration, or Render/Linux container build failures.
- **Decision:**
  1. **Shared `TaskApplicationService` (`src/agentforge/task_service.py`, `mcp_server.py`):** Extracted `submit_job`, `get_task_status`, `get_task_result`, `get_task_trace`, `compare_runs`, and `ping`/`server_info` out of `mcp_server.py` so both all `8` MCP tools and the dashboard REST API reuse identical validation, redaction, isolation, and 12-field contracts cleanly.
  2. **Same-Origin FastAPI Dashboard (`dashboard_api.py`, `static/dashboard.{html,css,js}`, `main.py`):** Served static assets (`pyproject.toml` `[tool.setuptools.package-data]`) at `/` and `/dashboard` plus scoped JSON routes (`/api/overview`, `POST /api/tasks`, `POST /api/tasks/summaries`, `/api/tasks/{job_id}/{status,result,trace}`, `/api/compare`) inside `StrictHostOriginMiddleware` and `RateLimitMiddleware`. Browser `POST` handlers enforce `Content-Type: application/json`, block `Sec-Fetch-Site: cross-site`, enforce body bounds, apply strict CSP (`script-src 'self'`), emit `X-Frame-Options: DENY` + `Cache-Control: no-store`, never expose `EMERGENCY_STOP` mutations or raw secrets, and keep `/api/overview` aggregate-only (hydrating session-tracked jobs from caller-supplied CSPRNG IDs via `/api/tasks/summaries`).
  3. **Packaging & Render Tuning (`requirements.lock`, `render.yaml`, `.github/workflows/ci.yml`):** Qualified Windows-only `pywin32==312 ; sys_platform == "win32"` so Linux Docker and Ubuntu CI installs succeed; added `AGENTFORGE_RATE_LIMIT_REQUESTS_PER_WINDOW: "240"` in `render.yaml` to accommodate shared reverse-proxy polling under `--no-proxy-headers`; added push/PR-only CI (`ruff`, `mypy`, offline `pytest`, `docker build`) with strictly zero scheduled keep-alive pings.
- **Consequences:** All `8` MCP tool contracts and security boundaries remain intact; wheel packaging confirmed all `3` dashboard static assets included cleanly; deployed on Render Free + Neon Free at commit `991c93e` and verified live (`/health`, `/ready`, `/dashboard`, `/mcp`).

---

## ADR-019: Dashboard Final Polish — Safe Partial-Task Retry, Evidence Classification Labels, Readable Trace & Judge Demo Experience
- **Date:** 2026-12-07
- **Status:** Accepted (Locally Implemented & Verified; Pending Manual `git commit` / `git push` and Render Redeploy)
- **Context:** Auditing the live AgentForge system highlighted four usability and transparency gaps for hackathon judges and operators: (1) failed/partial runs (e.g., transient `503`/`429` Gemini exhaustion vs permanent `401`/config failure) lacked failure-category diagnostics, circuit-cooldown visibility, and a safe way to retry failed branches without re-running completed branches or creating a misleading new job; (2) the Results and Trace tabs needed unmistakable separation between `SOURCED` (`EXTERNAL_SOURCE`), `COMPUTED` (`DETERMINISTIC_MATH`), and `REASONED` (`LOGICAL_REASONING`) claims so that `VERIFIED REASONED` findings are never misread as externally cited; (3) long execution traces needed collapsible sections, status/outcome filters, search, and mobile readability without altering backend trace fidelity; (4) first-time judges needed an immediate, prefilled multi-agent vs baseline demonstration task with an explicit live-run notice and zero auto-execution on load.
- **Decision:**
  1. **Atomic Durable Partial-Task Retry (`jobs/queue.py`, `orchestration/checkpoints.py`, `orchestration/dag.py`, `task_service.py`, `dashboard_api.py`):** Added `POST /api/tasks/{job_id}/retry` (CSRF/origin/rate-limit protected) backed by `TaskQueueRepository.requeue_resumable_job()` (`FOR UPDATE` on PostgreSQL, `BEGIN IMMEDIATE` on SQLite). Only `multi_agent` jobs in `PARTIAL`, `INTERRUPTED`, or `FAILED` state with remaining `attempt_count < max_attempts`, active provider circuit closed, `EMERGENCY_STOP` disabled, and queue capacity available are safely re-queued under the same `job_id`. Completed `TaskNode` outputs and `PIPELINE_PLAN_CHECKPOINT` remain intact while failed/cancelled branches reset to `PENDING` (clearing stale `output_summary` on rerun) and `VerificationCheckpoint`/`SynthesisCheckpoint` older than the latest `JOB_RESUMED_REQUEUED` event are ignored so stale summaries never mask recomputed synthesis. Duplicate clicks receive atomic `409 Conflict`; permanent config/auth failures (`401`/`403`/`404`) and exhausted caps refuse unsafe retry honestly.
  2. **Sanitized Failure & Circuit Diagnostics (`security/circuit_breaker.py`, `llm/*`, `mcp_schemas.py`, `task_service.py`):** Exposed `cooldown_remaining_seconds` + `status_snapshot()` across `CircuitBreaker`, `GeminiProvider`, `OpenAICompatibleProvider`, and `PacedLLMProvider`; added additive optional `failure_summary` and `retry_info` to `TaskStatusResponse` and `get_task_trace()` while preserving the strict 12-field `get_task_result` contract and all 8 MCP tool signatures.
  3. **Truthful Evidence Classification (`checkpoints.py`, `task_service.py`, `static/dashboard.*`):** Enriched verified findings, claims, and revisions with explicit `SOURCED` / `COMPUTED` / `REASONED` classification tags (`_classify_evidence_type`), keeping `VERIFIED` strictly independent of external sourcing, rendering real `source_attributions` or AST `expression` / checker notes where present, and never synthesizing URLs or fake attributions when absent.
  4. **Execution Trace Readability & Judge Demo Area (`static/dashboard.{html,css,js}`):** Wrapped all 5 trace tables in collapsible `<details>` sections with node/claim/event/ledger filters, failures-only toggle, case-insensitive search, empty states, and responsive wrapping without altering backend polling/data; added a **Try a Demo Task** card with an explicit Run Multi-Agent / Run Single-Agent Baseline / Run Paired Comparison selector and live execution notice.
- **Consequences:** Completed branches are preserved across partial recovery; duplicate clicks and cooldown/quota guards are enforced atomically; 12-field MCP compatibility and zero-cost limits remain unchanged. Until committed/pushed to GitHub and redeployed on Render, these enhancements live only in the local working tree (`https://agentforge-q7sc.onrender.com` remains on commit `991c93e`).





