# AgentForge

**A team of agents that has to show its evidence.**  
SEED Global Hackathon 2026 · Track: *Chain of Command*

## Current Status: AgentForge 2.0 Ready Locally (Light-Theme 3D Pipeline, SSE Stream, Agent Workspace & Analytics) + Render Baseline Deployed at `https://agentforge-q7sc.onrender.com`

- **Verified Live Render Deployment (`991c93e`; GitHub `origin/main` holds `4f5b771` containing Improvements A–D):**
  - Web Dashboard: `https://agentforge-q7sc.onrender.com/dashboard`
  - Streamable HTTP MCP Endpoint: `https://agentforge-q7sc.onrender.com/mcp`
  - Health / Readiness: `https://agentforge-q7sc.onrender.com/health` & `/ready`
  - Database: Neon Free Postgres (`cold-base-48274805` / `production`, configured in `neon.ts`)
- **AgentForge 2.0 Local Redesign (Currently Local, Verified Locally, Awaiting Manual Commit/Push & Subsequent Render Redeployment):** Complete light design system (`color-scheme: light`), lazy-loaded **Three.js 3D DAG Pipeline** (`three@0.169.0`, MIT) + **2D SVG DAG Fallback**, Server-Sent Events (`GET /api/tasks/{job_id}/stream`) with polling fallback, **Agent Workspace**, real-data **Interactive SVG Analytics**, safe partial-task retry (`POST /api/tasks/{job_id}/retry`), `SOURCED`/`COMPUTED`/`REASONED` evidence labels, collapsible/filterable Execution Trace, and **Try a Demo Task** judge experience.

### Setup (Local Python 3.12.x)

```powershell
cd C:\Projects\agentforge
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.lock
copy .env.example .env
```

Add `AGENTFORGE_GEMINI_API_KEY=<your-google-ai-studio-key>` to local `.env` when running live Gemini checks (never commit `.env`).

### OpenAI-Compatible Open-Weight Provider (Optional M9)

`GeminiProvider` (`gemini-3.5-flash-lite`) remains the default primary backend. To run against a local or hosted OpenAI-compatible open-weight server (e.g. Ollama, vLLM, LM Studio, Groq, OpenRouter, Together):

```powershell
$env:AGENTFORGE_LLM_PROVIDER = "openai_compatible"
$env:AGENTFORGE_OSS_BASE_URL = "http://127.0.0.1:11434/v1"
$env:AGENTFORGE_OSS_MODEL = "qwen2.5:7b"
# Optional if endpoint requires bearer auth:
# $env:AGENTFORGE_OSS_API_KEY = "<provider-token>"
```

### M9 Cross-Domain Blind Evaluation & FP/FN Calibration

See [docs/EVALUATION_REPORT.md](file:///C:/Projects/agentforge/docs/EVALUATION_REPORT.md) for the live `gemini-3.5-flash-lite` 15-prompt/5-domain benchmark, anonymized pairwise judge results, `16`-claim Reviewer FP/FN calibration matrix, and `5` sealed readiness probes, plus [docs/SEED_SUBMISSION_CHECKLIST.md](file:///C:/Projects/agentforge/docs/SEED_SUBMISSION_CHECKLIST.md) for the pre-submission checklist:

```powershell
$env:PYTHONPATH = "src"
# Offline deterministic smoke + calibration + 5 sealed probes:
.\.venv\Scripts\python.exe -m agentforge.evaluation --provider mock --run-eval --run-calibration --run-sealed
# Live Gemini Free-Tier benchmark (paced at 4.3s <= 15 RPM):
.\.venv\Scripts\python.exe -m agentforge.evaluation --provider gemini --pace-seconds 4.3 --json-out docs/eval_live_results.json --md-out docs/EVALUATION_REPORT.md
```

### Database Migrations (Alembic)

```powershell
.\.venv\Scripts\alembic upgrade head
```

### Run Local Server

```powershell
.\.venv\Scripts\uvicorn agentforge.main:app --app-dir src --host 127.0.0.1 --port 8000 --no-proxy-headers
```

- Web Dashboard UI: `GET http://127.0.0.1:8000/dashboard` (or `GET /`) — light-theme orchestration platform (**Overview & Launch** incl. Try a Demo Task, **Live Pipeline (3D/2D)** w/ camera/playback controls & inspector, **Agent Workspace**, **Results & Evidence** with `SOURCED`/`COMPUTED`/`REASONED` labels, collapsible/filterable **Execution Trace**, **Analytics & Compare**) sharing `TaskApplicationService` with `/mcp`.
- Dashboard API Routes (host/origin/CSRF/rate-limit protected): `GET /api/overview`, `POST /api/tasks`, `POST /api/tasks/summaries`, `POST /api/tasks/{job_id}/retry`, `GET /api/tasks/{job_id}/status`, `GET /api/tasks/{job_id}/result`, `GET /api/tasks/{job_id}/trace`, `GET /api/tasks/{job_id}/stream` (SSE), `GET /api/compare`.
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
