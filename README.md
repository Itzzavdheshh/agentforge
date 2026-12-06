# AgentForge

**A team of agents that has to show its evidence.**  
SEED Global Hackathon 2026 · Track: *Chain of Command*

## Current Status: Local Pre-Deploy Complete (M1–M7, M8A Local PG, M9 Eval & Dashboard Ready; Manual GitHub Push, Neon DB & Render Free Deploy Pending)

### Setup (Local Python 3.12.x)

```powershell
cd C:\Projects\agentforge
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.lock
copy .env.example .env
```

Add `AGENTFORGE_GEMINI_API_KEY=<your-google-ai-studio-key>` to local `.env` when running live Gemini checks (never commit `.env`).



```powershell
.\.venv\Scripts\alembic upgrade head
```

### Run Local Server

```powershell
.\.venv\Scripts\uvicorn agentforge.main:app --app-dir src --host 127.0.0.1 --port 8000 --no-proxy-headers
```

- Web Dashboard UI: `GET http://127.0.0.1:8000/dashboard` (or `GET /`) — dark responsive orchestration dashboard (Overview, Run a Task, Live Execution, Results, Execution Trace, Compare Runs) sharing `TaskApplicationService` with `/mcp`.
- Dashboard API Routes (host/origin/CSRF/rate-limit protected): `GET /api/overview`, `POST /api/tasks`, `POST /api/tasks/summaries`, `GET /api/tasks/{job_id}/status`, `GET /api/tasks/{job_id}/result`, `GET /api/tasks/{job_id}/trace`, `GET /api/compare`.
- Liveness check: `GET http://127.0.0.1:8000/health`
- Readiness & budget probe: `GET http://127.0.0.1:8000/ready`
- Streamable HTTP MCP endpoint: `http://127.0.0.1:8000/mcp` (tools: `ping`, `server_info`, `run_task`, `get_task_status`, `get_task_result`, `get_task_trace`, `run_single_agent`, `compare_runs`)
- CI Workflow: [ci.yml](file:///C:/Projects/agentforge/.github/workflows/ci.yml) runs Ruff, strict Mypy, offline Pytest, and Docker build validation on `push` / `pull_request` (strictly zero `schedule` cron pings).
- Note: Pass `--no-proxy-headers` for direct uvicorn exposure so Uvicorn does not rewrite `scope["client"]` from localhost `X-Forwarded-For` before `RateLimitMiddleware` checks `AGENTFORGE_TRUSTED_PROXY_IPS`. Behind an authorized reverse proxy, configure `--proxy-headers --forwarded-allow-ips=<proxy-ip>` matching `AGENTFORGE_TRUSTED_PROXY_IPS`.

### Production Launcher & Cloud Deployment Packaging (M8A)

See [HOSTING_AND_DEPLOYMENT.md](file:///C:/Projects/agentforge/HOSTING_AND_DEPLOYMENT.md) for the verified platform comparison (Google Cloud Run + Neon, Fly.io, Railway, Render), Docker container instructions (`Dockerfile`, `.dockerignore`, `fly.toml`, `render.yaml`), and mandatory pre-deployment PostgreSQL concurrency verification:

```powershell
# Validates production host/origin/proxy settings, applies `alembic upgrade head`, and runs Uvicorn:
.\.venv\Scripts\python -m agentforge.deployment
```

### Operator-Only `EMERGENCY_STOP` CLI

```powershell
.\.venv\Scripts\python -m agentforge.security.operator status
.\.venv\Scripts\python -m agentforge.security.operator enable --operator-id ops --reason maintenance
.\.venv\Scripts\python -m agentforge.security.operator disable --operator-id ops --reason resumed
```

### Quality & Verification Checks

```powershell
.\.venv\Scripts\ruff check src tests alembic
.\.venv\Scripts\mypy src tests
.\.venv\Scripts\pytest -v
```
