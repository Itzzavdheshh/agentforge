# AgentForge — Strict ₹0 / \$0 Hosting, Timeout Model & Deployment Guide (`2026-12-02`)

**Financial Policy:** Strict **₹0 / \$0** — zero credit cards, zero automatic overage billing, zero paid upgrades or minimum-instance charges.

> **Dual Verdict Summary (`2026-12-02` Verified Investigation):**
> - **A. Financial Feasibility (`₹0 / \$0` Enforcement): `PASS` (ONLY WITHOUT A PAYMENT METHOD ON FILE)** — Render Hobby Free (`0` card) + Neon Free (`0` card) + Gemini API Free Tier (`gemini-3.5-flash-lite`, `0` card/billing account) enforce hard suspension/rejection with `$0` bill risk. *(Warning: attaching a credit card to Render triggers supplementary overage charges such as `$0.15/GB` above `5 GB` outbound bandwidth even when all services use Free instances!)*
> - **B. Functional Feasibility for Disconnected `>15m` Background Tasks: `FAIL`** — Render Free provides **`0` Background Workers** and spins down (`SIGTERM`) Web Services after **`15 minutes` without inbound HTTP/WebSocket traffic** (`0` CPU; ephemeral local disk wiped). GitHub Actions `*/5` keep-alive is rejected (best-effort/dropped crons, private quota exhaustion, GitHub AUP mismatch, and because AgentForge's worker polls Neon every `5.0s` while awake, continuous uptime burns Neon's `100 CU-hrs/mo` cap in `~400 hours / 16.67 days`).
> - **C. Hackathon Demonstration Feasibility: `CONDITIONAL`** — Fully viable for live mentor/judge demos when pre-warmed (`/health` + `/ready`), actively polled within `< 15m` windows, and operated inside free Render/Neon/Gemini quotas.

---

## 1. Zero-Cost Feasibility Classification Matrix (Verified 2026-12-02)

| Candidate Stack | Credit Card Required? | Official Free Limits (2026) | Overage Behavior | Technical Fit for AgentForge (`/mcp` + Background Worker + Durable PG) | Zero-Cost Financial / Functional Verdicts |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Render Free Web Service + Neon Free Postgres** | **No** (both services require `0` payment methods) | **Render Hobby/Free:** `750 instance hrs/mo`, `512 MB RAM`, `0.1` CPU, **`5 GB/mo`** outbound bandwidth, **`500`** build pipeline min/mo, **`100-minute`** HTTP response timeout; **no free Background Workers**.<br>**Neon Free:** `100 CU-hr/mo` (0.25–2 CU, scales to 0 after 5m idle), `1 GB` storage/project, `5 GB/mo` egress, built-in PgBouncer pooler | **Hard Quota Suspend / Reject (`$0` WITHOUT card):** Without a payment method, Render suspends Free services past `750h`/`5 GB` & pauses new builds past `500` min; Neon suspends compute past `100 CU-hr`/`5 GB` & blocks writes past `1 GB`. *(With a card attached, Render bills `$0.15/GB` bandwidth overages even on Free instances!)* | Runs Docker (`Dockerfile` + `/mcp` + `/dashboard`, `121.09 MB` RSS < `512 MB` RAM), periodic orphan recovery (`runner.py`). **Functional blocker:** 15m idle `SIGTERM` spin-down stops the in-process worker; `>= 2` interruptions or uncheckpointed `single_agent` stops -> `INTERRUPTED`. Demo-ready when pre-warmed and polled `< 15m`. | **Financial: `PASS` (no card)** / **Functional >15m: `FAIL`** / **Demo: `CONDITIONAL`** |
| **Railway Free Plan + Neon Free Postgres** | **No** (GitHub/account verification only) | **Railway Free:** `$1/mo` usage credit (`0.5 GB RAM` max, `1 vCPU`, sleeps 5–10m after outbound inactivity).<br>**Neon Free:** as above | **Hard Pause (`$0` possible charges):** Services pause cleanly once `$1/mo` credit depletes. | Same idle-sleep constraint (5–10m inactivity) plus tighter active runtime budget (`$1/mo` metered RAM/CPU) than Render's 750h pool. | **Financial: `PASS`** / **Functional: `FAIL`** *(Same free-tier idle sleep limitation)* |
| **Google Cloud Run + Neon Free Postgres** | **Yes** (**Cloud Billing Account + Card Mandatory**) | Always Free: `180k vCPU-s` (`request-based`) or `240k vCPU-s` (`instance-based`), `360k`/`450k GiB-s`, `2M reqs`, `1 GiB` NA egress; Artifact Registry `0.5 GB`; Cloud Build `2,500 min` | **Charge Risk Exists:** Even with Cloud Run Spend Cap Budgets, Google documents **several-minute enforcement latency** where overages bill normally, and Spend Caps do **not** stop Artifact Registry (`>0.5 GB`) or egress outside North America (`$0` free outside NA!). | Request-based CPU throttling freezes `BackgroundJobDispatcher` between requests; `--no-cpu-throttling` (instance-based) bills idle tail lifetime (~15m/wake) and risks billing once `240k vCPU-s` runs out. | **CONDITIONAL (Rejected under ₹0/\$0 rule)** |
| **Oracle Cloud Always Free** | **Yes** (`$1` auth hold; prepaid/virtual cards rejected) | Always Free VMs / DBs while untouched inside free shapes | Manual PAYG upgrade (`$100` hold) / provisioning non-free shapes incurs charges. | Requires card upfront; violates no-card / zero-billing-account risk minimization. | **CONDITIONAL (Rejected)** |
| **Fly.io** | **Yes** (after 7-day `$1` trial) | `$5/mo` Free allowance for personal orgs (`shared-cpu-1x`) | **Auto-bills from `$0.00`** once usage crosses `$5` (loses credit cleanly!). | Good technical fit, but automatic Pay-As-You-Go billing violates strict ₹0/\$0 rule. | **FAIL** |
| **Koyeb** | **Yes** (`$29` pre-auth hold) | `1` free web service (`512 MB`, `0.1 vCPU`, Frankfurt/DC) + `1 GB` DB (`5 compute hrs`) | Pay-per-second auto-billing beyond free quotas/bandwidth. | Card hold + automatic metered overages violate strict ₹0/\$0 rule. | **FAIL** |
| **Hugging Face Spaces (Docker)** | **Yes (PRO `$9/mo`)** | Static HTML/JS only on free tier; `cpu-basic` (`2 vCPU`/`16 GB`) Docker requires PRO (`$9/mo`) | Requires paid PRO subscription (`$9/mo`). | Cannot run Docker MCP server on `$0` free account. | **FAIL** |

### Official Documentation Checked (`2026-12-02`)
- **Gemini API Free Tier, Models & Pricing:** `https://ai.google.dev/gemini-api/docs/pricing`, `https://ai.google.dev/gemini-api/docs/models`, `https://aistudio.google.com/docs/rate-limits` (`gemini-3.5-flash-lite` verified live via `client.models.list()` as `models/gemini-3.5-flash-lite` with `1,048,576` input / `65,536` output limit, and observed live Free Tier quota `GenerateRequestsPerMinutePerProjectPerModel-FreeTier = 15 RPM` on `generativelanguage.googleapis.com/generate_content_free_tier_requests`; Free Tier is `$0` input/output without billing attached and returns `429 RESOURCE_EXHAUSTED` at limit; Free Tier prompts may be used by Google for product improvement; Grounding with Google Search is NOT enabled in `gemini.py`).
- **Google Cloud Run Pricing & Always Free:** `https://cloud.google.com/run/pricing`, `https://cloud.google.com/billing/docs/how-to/spend-cap` / `budgets`.
- **Artifact Registry & Cloud Build Free Tiers:** `https://cloud.google.com/artifact-registry/pricing` (`0.5 GB-mo`) and `https://cloud.google.com/build/pricing` (`2,500 build-min/mo`).
- **Neon Free Plan & Connection Pooling:** `https://neon.com/pricing`, `https://neon.com/docs/introduction/plans`, `https://neon.com/docs/connect/connection-pooling` (`-pooler` `statement_cache_size=0`).
- **Render Official Docs:** `https://render.com/docs/free`, `https://render.com/docs/web-services` (`100-minute` HTTP response timeout; unbounded WebSockets until restart/redeploy), `https://render.com/docs/ddos-protection`, `https://render.com/docs/uptime-best-practices`, `https://render.com/docs/configure-cloudflare-dns`, `https://render.com/docs/outbound-bandwidth` (`5 GB/mo` Hobby, `$0.15/GB`), `https://render.com/docs/faq`, `https://render.com/pricing`.
- **Cloudflare Official Docs:** `https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/` (`125s` Proxy Read Timeout, `30s` Proxy Write Timeout on non-Enterprise zones; up to `6,000s` on Enterprise).
- **GitHub Docs:** `https://docs.github.com/en/billing/managing-billing-for-product-usage/managing-billing-for-github-actions/about-github-actions-billing`, `https://docs.github.com/en/actions/writing-workflows/choosing-when-your-workflow-runs/events-that-trigger-workflows#schedule`, `https://docs.github.com/en/actions/reference/actions-limits`.
- **Alternatives Checked (`2026-12-02`):** `https://fly.io/docs/about/pricing/`, `https://docs.railway.com`, `https://koyeb.com`, `https://huggingface.co/pricing`, `https://oracle.com/cloud/free/`, `https://supabase.com/pricing`, `https://vercel.com/docs/functions/limitations`.

### Verified Five-Layer Timeout Model on Render Free
1. **Render Origin HTTP Response Limit:** `100 minutes` per request/response cycle (`https://render.com/docs/web-services`), WebSockets unbounded until restart/redeploy. Does **not** extend async background work past `15m` idle spin-down because `run_task` returns `QUEUED` immediately.
2. **Intermediary Proxy Timeout (`*.onrender.com` = `UNVERIFIED`):** Render routes traffic through Cloudflare DDoS/LB protection (`CF-Ray` forwarded), **without publishing internal Cloudflare timeout configuration on `*.onrender.com`**, so any internal edge proxy cap is **UNVERIFIED**. Only user-configured orange-cloud custom domains on Free/Pro/Business Cloudflare DNS are documented as enforcing Cloudflare's **`125-second` Proxy Read Timeout** (`30s` write timeout).
3. **MCP Client / Hackathon Timeout:** Calling clients (`mcp` / `httpx` / SEED `< 30s` rule) enforce their own request timeouts; an un-warmed Render `~1-minute` cold start exceeds short client timeouts unless pre-warmed via `/health`.
4. **Application Timeouts:** AgentForge runs Uvicorn (not Gunicorn `--timeout 30s`), returning DB-backed MCP/dashboard responses in `< 2s` warm, with bounded external provider/web HTTP timeouts (`30s` Gemini, `15s` SSRF fetch).
5. **Render Free `15-Minute` Idle Spin-Down & Ephemeral Restarts:** Halts `BackgroundJobDispatcher` (`0` CPU) after `15m` without inbound HTTP/WS traffic; Neon persists checkpoints across restarts (`1` multi-agent recovery allowed up to `max_job_recovery_attempts=2`; `single_agent` marks `INTERRUPTED`).

---

## 3. Manual Click-by-Click Deployment Guide (GitHub + Neon Free + Render Free, Strictly Zero-Card)

### Step A — GitHub Repository & CI (`.github/workflows/ci.yml`)
- Verify local tree (`git check-ignore -v .env .venv agentforge.db`), manually create a GitHub repository, run `git commit` + `git push`, confirm CI passes (`ruff`, `mypy`, offline `pytest`). **Never attach keep-alive cron jobs.**

### Step B — Neon Free PostgreSQL (`https://neon.com`, Zero Card)
1. Sign up/in to Neon without entering a payment card -> **New Project** (`Postgres 16/17`, Free Tier).
2. Create an isolated branch (e.g. `m8a-test`) for verification, copy its connection string, run locally:
   - `$env:AGENTFORGE_TEST_POSTGRES_URL="<isolated-test-branch-url>"; .\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py` (`3/3` expected).
3. Copy the **`main` branch pooled (`-pooler`)** connection string (kept secret; `storage/db.py` automatically normalizes `?sslmode=require&channel_binding=require` and sets `statement_cache_size=0`). Apply schema (`alembic upgrade head`, which also runs automatically inside `Dockerfile` startup via `python -m agentforge.deployment`).

### Step C — Render Free Docker Web Service (`https://render.com`, Zero Card)
1. Sign up/in to Render using GitHub **without attaching any payment card** (do NOT enter card details in Workspace Billing).
2. **New +** -> **Web Service** (or **Blueprint** targeting `render.yaml`) -> connect the AgentForge GitHub repo -> confirm **Docker** runtime and **Free (`$0/month`)** instance type (zero Background Workers, zero Render Postgres add-ons).
3. Configure **Environment Variables** matching [`render.yaml`](file:///C:/Projects/agentforge/render.yaml):
   - `AGENTFORGE_DATABASE_URL`: Neon `main` `-pooler` PostgreSQL URI.
   - `AGENTFORGE_GEMINI_API_KEY`: Google AI Studio Free Tier key.
   - `AGENTFORGE_OPERATOR_ADMIN_TOKEN`: Fresh random 32+ char token (`python -c "import secrets; print(secrets.token_urlsafe(32))"`).
   - `AGENTFORGE_ALLOWED_HOSTS`: JSON list with exact Render hostname, e.g. `["your-service.onrender.com"]`.
   - `AGENTFORGE_ALLOWED_ORIGINS`: JSON list with exact HTTPS origin, e.g. `["https://your-service.onrender.com"]` (required so `/dashboard` browser `POST /api/tasks` passes `StrictHostOriginMiddleware`).
   - Already defaulted in `render.yaml`: `PORT=10000`, `AGENTFORGE_ENV=production`, `AGENTFORGE_UVICORN_WORKERS=1`, `AGENTFORGE_MAX_ACTIVE_JOBS=1`, `AGENTFORGE_MAX_CONCURRENT_SPECIALISTS=2`, `AGENTFORGE_WORKER_POLL_INTERVAL_SECONDS=5.0`, `AGENTFORGE_RATE_LIMIT_REQUESTS_PER_WINDOW=240`.
4. Deploy and verify externally: warm `/health`, verify `/ready` (`database: ok`), open `/dashboard`, and run live Python `mcp.Client` / `@modelcontextprotocol/inspector --cli https://your-service.onrender.com/mcp`.
5. **Cleanup/Rollback:** Suspend or delete the Render service & Neon project (`$0` residual cost).
