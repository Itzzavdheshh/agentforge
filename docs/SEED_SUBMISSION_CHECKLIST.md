# AgentForge — SEED Global Hackathon 2026 Submission Checklist

Verified directly against official hackathon submission guidelines (*SEED Hackathon 2026 — Submission rules* & *Build your MCP server*):

## 1. The Four Mandatory Submission Requirements

| # | Requirement | Official Rule Summary | Current AgentForge Status | Action Owner & Verification |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **One Working Public HTTPS `/mcp` Endpoint** | Publicly hosted from anywhere (NO `localhost`, NO `127.0.0.1`, NO temporary `ngrok`/Cloudflare laptop tunnel), **NO login/password/API key/token**, Streamable HTTP `/mcp`, zero `401`/`403` errors, non-blocking `< 30s` async tool receipt. | **Local M7 `/mcp` Verified; Public Deploy Pending Host Choice (`M8A`)** | Review `HOSTING_AND_DEPLOYMENT.md` & `ADR-016` (Render Free has 15m idle spin-down limit; use no-sleep continuous Docker host or strictly `< 15m` actively-polled evaluation with explicit caveat). Once live, run external Python `mcp.Client` + `@modelcontextprotocol/inspector --cli`. |
| **2** | **Presentation Material on Official Google Form** | Slides / pitch deck, architecture/evaluation document, and 3-minute demo video clearly labeled per form entry (submitted via Google Form when sent before finale — not via email/WhatsApp). | **Technical Docs & Live M9 Metrics Ready (`EVALUATION_REPORT.md`); Slides & Video Manual** | Export honest metrics from `docs/EVALUATION_REPORT.md`, prepare concise pitch deck covering dynamic Team vs. Baseline verification (`Chain of Command`), record 3-minute MCP demo video, and upload cleanly when the form arrives. |
| **3** | **Every GitHub Repository Shared (`tech@seedglobaleducation.com`)** | Share **all** project repositories with full commit history (if private: Settings -> Collaborators -> add `tech@seedglobaleducation.com`; NEVER send `.zip`, Drive folders, or screenshots). | **Uncommitted Local Workspace (`git status` tracked)** | Review `git status` & `git check-ignore -v .env .venv agentforge.db`, commit cleanly locally (`git add` / `git commit`), push to GitHub, invite `tech@seedglobaleducation.com` if private, and submit exact repo URL. |
| **4** | **Mentor Call Booked & Attended (Disqualification Rule)** | Mandatory 30-minute mentor pressure-test session; booking without attending counts as failure/disqualification. | **Manual User Action Pending** | Book slot immediately upon receiving SEED booking link, bring live `/mcp` URL + `EVALUATION_REPORT.md` + `TRACE_MATRIX`, and attend cleanly. |

---

## 2. Six MCP Endpoint Technical Rules Verification (`Build your MCP server`)

- [x] **Rule 1 — No Login / Key / Token on `/mcp`:** `src/agentforge/main.py` exposes `/mcp` unauthenticated (operator-only `EMERGENCY_STOP` remains strictly CLI/DB isolated; `MCP` returns zero tokens/credentials).
- [ ] **Rule 2 — Public HTTPS From Anywhere:** Pending user-approved public deployment (`HOSTING_AND_DEPLOYMENT.md`).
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

- **Target Endpoints (Populated Once Deployed on Render Free):**
  - Public Streamable HTTP MCP Endpoint: `https://<your-render-service>.onrender.com/mcp`
  - Public Evidence Dashboard: `https://<your-render-service>.onrender.com/dashboard`
  - Health & Readiness Probes: `https://<your-render-service>.onrender.com/health` & `/ready`
- **Curated Low-Cost Demo Task Examples (Built into Dashboard Presets):**
  1. *Finance ROI & Payback Math:* `$120,000` automation cost vs `$8,500` savings and `$3,000` monthly fees -> tests `COMPUTED` AST verification vs self-reported baseline.
  2. *Systems SLA Outage Math:* `99.9%` vs `99.95%` over `43,200` minutes (`30` days) -> fast deterministic numeric delta demo.
  3. *Adversarial Abstention Trap:* Q1 `$2.00M` revenue with omitted expenses/Q2 numbers -> verifies fail-closed gap reporting instead of hallucinated figures.
- **3-Minute Live Demo / Video Plan:**
  - `0:00–0:35` — Warm `/health` + show Overview (DB readiness, worker status, 24h budget guardrail, tagline).
  - `0:35–1:40` — Submit **"Paired Comparison (Team + Baseline)"** on the Finance ROI preset from `/dashboard`, show immediate `QUEUED` `job_id`s, watch Live Execution stages (`PLANNING -> EXECUTING -> VERIFYING -> SYNTHESIZING`).
  - `1:40–2:25` — Open **Results** (expand Evidence Sources & Verified Findings with AST expressions) + **Execution Trace** (DAG nodes, claim revisions, peer messages, ledger).
  - `2:25–3:00` — Open **Compare Runs** (`verified_findings_delta` vs token/latency overhead) + quick `@modelcontextprotocol/inspector` `/mcp` verification + honest limitations (`15m` Render idle spin-down, `15 RPM` Gemini Free tier).
- **SEED Presentation Slide Outline:** (1) Problem: Multi-agent hallucinations & unverified answers; (2) AgentForge Architecture: Lead DAG + `PeerMessageBus` + Isolated 3-Way Verification (`SOURCED`/`COMPUTED`/`REASONED`) + Fail-Closed Crash Checkpoints; (3) Durable PG Queue + Strict `₹0` Engineering; (4) Live MCP Contract + Dashboard Walkthrough; (5) Honest M9 Benchmark Trade-Offs (`57` verified claims vs `0`, `6–4–5` blind judge, `0% FP/0% FN` calibration vs `1.64x` token / `3.47x` latency overhead & `pol_03` fix).
