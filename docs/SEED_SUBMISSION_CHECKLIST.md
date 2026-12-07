# AgentForge — SEED Global Hackathon 2026 Submission Checklist

Verified directly against official hackathon submission guidelines (*SEED Hackathon 2026 — Submission rules* & *Build your MCP server*):

## 1. The Four Mandatory Submission Requirements

| # | Requirement | Official Rule Summary | Current AgentForge Status | Action Owner & Verification |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **One Working Public HTTPS `/mcp` Endpoint** | Publicly hosted from anywhere (NO `localhost`, NO `127.0.0.1`, NO temporary `ngrok`/Cloudflare laptop tunnel), **NO login/password/API key/token**, Streamable HTTP `/mcp`, zero `401`/`403` errors, non-blocking `< 30s` async tool receipt. | **LIVE (`https://agentforge-q7sc.onrender.com/mcp`, Baseline `991c93e`)** | Verified live `/health` (`200`), `/ready` (`database: ok`), Streamable HTTP `/mcp` listing all `8` tools (`ping`, `server_info`, `run_task`, `get_task_status`, `get_task_result`, `get_task_trace`, `run_single_agent`, `compare_runs`), plus live `multi_agent`, `single_agent`, and `compare_runs`. Pre-warm `/health` before demo (`Render Free` 15m idle spin-down caveat). |
| **2** | **Presentation Material on Official Google Form** | Slides / pitch deck, architecture/evaluation document, and 3-minute demo video clearly labeled per form entry (submitted via Google Form when sent before finale — not via email/WhatsApp). | **Technical Docs & Live M9 Metrics Ready (`EVALUATION_REPORT.md`); Slides & Video Manual** | Export honest metrics from `docs/EVALUATION_REPORT.md`, prepare concise pitch deck covering dynamic Team vs. Baseline verification (`Chain of Command`), record 3-minute demo video using `/dashboard` (`Try a Demo Task`) + `/mcp`, and upload cleanly when the form arrives. |
| **3** | **Every GitHub Repository Shared (`tech@seedglobaleducation.com`)** | Share **all** project repositories with full commit history (if private: Settings -> Collaborators -> add `tech@seedglobaleducation.com`; NEVER send `.zip`, Drive folders, or screenshots). | **Repo Pushed up to `4f5b771` (`Itzzavdheshh/agentforge`); AgentForge 2.0 3D/Light UI Uncommitted** | Review `git status`, commit and push AgentForge 2.0 UI + backend SSE/trace enrichments to `origin/main`, redeploy Render, verify repo visibility / add `tech@seedglobaleducation.com` if private, and submit exact repo URL. |
| **4** | **Mentor Call Booked & Attended (Disqualification Rule)** | Mandatory 30-minute mentor pressure-test session; booking without attending counts as failure/disqualification. | **Manual User Action Pending** | Book slot immediately upon receiving SEED booking link, bring live `/mcp` URL + `EVALUATION_REPORT.md` + `TRACE_MATRIX`, and attend cleanly. |

---

## 2. Six MCP Endpoint Technical Rules Verification (`Build your MCP server`)

- [x] **Rule 1 — No Login / Key / Token on `/mcp`:** `src/agentforge/main.py` exposes `/mcp` unauthenticated (operator-only `EMERGENCY_STOP` remains strictly CLI/DB isolated; `MCP` returns zero tokens/credentials).
- [x] **Rule 2 — Public HTTPS From Anywhere:** Verified live at `https://agentforge-q7sc.onrender.com/mcp` (`client.list_tools()` + `ping` + `run_task` + `get_task_result` + `compare_runs`; baseline `991c93e`). Note Render Free `15m` idle spin-down requires `/health` pre-warm before cold external calls.
- [x] **Rule 3 — Zero Permission Errors (`401`/`403`):** Validated host/origin middleware passes configured external client origins cleanly while blocking forged `Host`/`Origin` attacks (`StrictHostOriginMiddleware`).
- [x] **Rule 4 — Streamable HTTP (`/mcp`):** Mounted natively via `mcp==2.3.0` `MCPServer.streamable_http_app(streamable_http_path="/mcp", stateless_http=True)` with `redirect_slashes=False` (no `307`).
- [x] **Rule 5 — Every Tool Works Clearly Without Crashing:** All `8` registered MCP tools (`ping`, `server_info`, `run_task`, `get_task_status`, `get_task_result`, `get_task_trace`, `run_single_agent`, `compare_runs`) verified end-to-end returning explicit plain-text opaque validation errors on missing/bad IDs.
- [x] **Rule 6 — Quick Async Answers (`< 30s`):** `run_task` & `run_single_agent` enqueue in `< 2.0s` returning `job_id` immediately; status/12-field result/trace polled separately.

---

## 3. Pre-Commit Secrets & Cleanliness Guardrails

Before running manual `git init`/`git add`/`git commit`/`git push`:
1. Confirm `.env`, `.venv/`, and `*.db` remain excluded (`git check-ignore -v .env .venv agentforge.db`).
2. Confirm no scratch files remain (`docs/.eval_scratch/`, `docs/.eval_checkpoint.json` deleted cleanly).
3. Point of contact in SEED Pack if questions arise: **Nikhil Agarwal** (`nikhil@seedglobaleducation.com` · `+91 84988 58029`).

---

## 4. Public Endpoints, Demo Plan & Hackathon Presentation Outline

- **Live Public Endpoints (Currently Served by Verified Render Baseline `991c93e`; Improvements A–D Pushed to GitHub in `4f5b771` but Not Confirmed Deployed; AgentForge 2.0 Awaiting Manual Commit/Push & Render Redeployment):**
  - Public Streamable HTTP MCP Endpoint: `https://agentforge-q7sc.onrender.com/mcp`
  - Public Evidence Dashboard: `https://agentforge-q7sc.onrender.com/dashboard`
  - Health & Readiness Probes: `https://agentforge-q7sc.onrender.com/health` & `https://agentforge-q7sc.onrender.com/ready`
- **Primary Judge Demo Prompt (`Try a Demo Task` Built into Overview / Dashboard):**
  - *App Reliability, Performance & Cost Reduction:* `"An application has 10,000 daily active users and an average API response time of 250 ms. Its monthly infrastructure cost is $2,000. Evaluate its reliability and performance, calculate the impact of a 15% infrastructure cost reduction, and recommend measurable improvements. Clearly distinguish calculations from engineering recommendations and identify information that cannot be independently verified."`
- **3-Minute Live Demo / Video Plan:**
  - `0:00–0:35` — Warm `/health` + show Overview (DB readiness, worker status, 24h budget guardrail, **Try a Demo Task** area).
  - `0:35–1:40` — Click **"Run Multi-Agent"** or **"Run Paired Comparison (Team + Baseline)"** on the Demo Task from `/dashboard`, show immediate `QUEUED` `job_id`s, watch Live Execution stages (`PLANNING -> EXECUTING -> VERIFYING -> SYNTHESIZING`) and provider failure/retry panel if triggered.
  - `1:40–2:25` — Open **Results** (highlight `SOURCED` vs `COMPUTED` AST math vs `REASONED` logical claims and `VERIFIED ≠ Externally Sourced` legend) + **Execution Trace** (expand/filter collapsible DAG nodes, claim revisions, peer messages, events, and ledger).
  - `2:25–3:00` — Open **Compare Runs** (`verified_findings_delta` vs token/latency overhead) + quick Python `mcp.Client` / `@modelcontextprotocol/inspector` `/mcp` verification + honest limitations (`15m` Render idle spin-down, `15 RPM` Gemini Free tier).
- **SEED Presentation Slide Outline:** (1) Problem: Multi-agent hallucinations & unverified answers; (2) AgentForge Architecture: Lead DAG + `PeerMessageBus` + Isolated 3-Way Verification (`SOURCED`/`COMPUTED`/`REASONED`) + Fail-Closed Crash Checkpoints; (3) Durable PG Queue + Strict `₹0` Engineering; (4) Live MCP Contract + Dashboard Walkthrough; (5) Honest M9 Benchmark Trade-Offs (`57` verified claims vs `0`, `6–4–5` blind judge, `0% FP/0% FN` calibration vs `1.64x` token / `3.47x` latency overhead & `pol_03` fix).
