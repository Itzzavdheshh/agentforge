# Next Execution Steps — Manual GitHub Push, Neon Free DB, Render Free Deploy & Live Public Verification (`Stages 2–5 & Live Stage 6`)

## Local Code, CI & Dashboard Complete (`100%` Zero-Cost Prep Verified Locally)
- All local milestones (`M1`–`M7`, `M8A` packaging, `M9` eval/calibration), `.github/workflows/ci.yml` (push/PR only, zero cron), Linux-safe `requirements.lock`, `render.yaml` (`240/60s` shared-proxy rate limit headroom), and the dark responsive `/dashboard` UI + APIs (`TaskApplicationService` reused across `/mcp` and `/dashboard`) are implemented and verified locally.
- The **only remaining blockers** require manual user execution (no payment card, strict ₹0/$0):

---

## Step-by-Step Manual Boundaries (Stages 2–4, Then Agent Live Verification)

1. **Stage 2 — Create GitHub Repo & Push Manually (NEVER share secrets; `.env`/`.venv`/`*.db` gitignored):**
   ```powershell
   cd C:\Projects\agentforge
   git status
   git check-ignore -v .env .venv agentforge.db
   git init -b main
   git add .
   git commit -m "AgentForge M1-M9, CI, and Dashboard ready for zero-cost SEED demo"
   git remote add origin https://github.com/<your-username>/<your-repo>.git
   git push -u origin main
   ```
   Confirm GitHub Actions CI passes on GitHub (including Docker image build) and share repo access with `tech@seedglobaleducation.com` if private.

2. **Stage 3 — Provision Neon Free PostgreSQL (`https://neon.com`, NO credit card):**
   - Create project (`Postgres 16/17`, Free Tier).
   - Create an `m8a-test` branch and run locally:
     `$env:AGENTFORGE_TEST_POSTGRES_URL="<isolated-test-branch-url>"; .\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py`
   - Copy the `main` branch **`-pooler`** connection URL cleanly for Render.

3. **Stage 4 — Provision Render Free Docker Web Service (`https://render.com`, NO credit card in Workspace Billing!):**
   - **New +** -> **Web Service** / **Blueprint** (`render.yaml`), `runtime: docker`, `plan: free` (`$0/month`).
   - Add env vars in Render Dashboard: `AGENTFORGE_DATABASE_URL`, `AGENTFORGE_GEMINI_API_KEY`, `AGENTFORGE_OPERATOR_ADMIN_TOKEN`, `AGENTFORGE_ALLOWED_HOSTS='["<your-service>.onrender.com"]'`, `AGENTFORGE_ALLOWED_ORIGINS='["https://<your-service>.onrender.com"]'`.
   - Confirm `/health` and `/ready` (`database: ok`), then share ONLY the **public HTTPS base URL** (`https://<your-service>.onrender.com`) so Stages 5–6 live public verification (`/mcp` + `/dashboard`) can run immediately.

