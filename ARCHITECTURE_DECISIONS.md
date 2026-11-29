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

