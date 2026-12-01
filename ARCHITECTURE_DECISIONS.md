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

