# Next Execution Steps — Commit/Push AgentForge 2.0 Redesign, Redeploy Render & Complete SEED Submission

## Current Verified Baseline
- **GitHub (`origin/main`):** Pushed through `4f5b771` (M1–M9 + Neon DB + Dashboard Polish A–D).
- **Neon Free Postgres (`cold-base-48274805` / `production`):** Live and wired via `DATABASE_URL` (`-pooler`) & `DATABASE_URL_UNPOOLED`.
- **Render Free Web Service (`https://agentforge-q7sc.onrender.com`):** Live on baseline deployment (`/health`, `/ready`, `/dashboard`, and Streamable HTTP `/mcp` with all 8 tools verified).
- **Local Uncommitted AgentForge 2.0 (`ADR-020`):** Complete light design system, lazy-loaded **Three.js 3D DAG Pipeline** + **2D SVG Fallback**, SSE live stream (`/api/tasks/{job_id}/stream`), **Agent Workspace**, **Interactive SVG Analytics**, trace cross-navigation, and updated documentation are verified locally (`ruff`, `mypy`, `pytest`, wheel packaging, and live headless Chrome audit).

---

## Exact Next Actions (Manual User Execution Required)

1. **Review, Commit, and Push AgentForge 2.0 to `origin/main` (No Secrets Committed):**
   ```powershell
   cd C:\Projects\agentforge
   git status
   git check-ignore -v .env .venv agentforge.db
   git add -A
   git commit -m "feat(ui): AgentForge 2.0 light theme, 3D DAG pipeline, SSE stream, workspace & analytics"
   git push origin main
   ```
   Wait for GitHub Actions CI (`ruff`, `mypy`, offline `pytest`, Docker build) to go green.

2. **Redeploy & Verify Live on Render Free (`https://agentforge-q7sc.onrender.com`):**
   - Wait for or trigger automatic Render deploy of the new `main` commit.
   - Warm `https://agentforge-q7sc.onrender.com/health` (`200 ok`) and `/ready` (`database: ok`).
   - Open `https://agentforge-q7sc.onrender.com/dashboard` and confirm:
     - Clean complete light theme across Overview, Live Pipeline (3D + 2D), Agent Workspace, Results & Evidence, Trace, and Analytics.
     - Run the prefilled **Try a Demo Task** prompt (or Paired Comparison), watch real stages animate in the **Live 3D Pipeline** via SSE, inspect nodes in Agent Workspace, check `SOURCED`/`COMPUTED`/`REASONED` labels, and test Compare & Charts.
   - Verify `/mcp` remains compliant: `npx @modelcontextprotocol/inspector --cli https://agentforge-q7sc.onrender.com/mcp --method tools/list`.

3. **Optional — Isolated Neon Test Branch Verification of `test_m8a_postgres_concurrency.py`:**
   - Only against an **isolated** Neon test branch (never `production`, because the test resets tables):
     ```powershell
     $env:AGENTFORGE_TEST_POSTGRES_URL="<isolated-test-branch-url>"
     .\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py
     ```

4. **Complete SEED Global Hackathon Submission (`AC-20`):**
   - Ensure `tech@seedglobaleducation.com` has repo access if private.
   - Prepare final slides referencing `docs/EVALUATION_REPORT.md` & record the 3-minute live demo video (`docs/SEED_SUBMISSION_CHECKLIST.md`).
   - Submit the official Google Form and book/attend the mandatory 30-minute mentor pressure-test call.

