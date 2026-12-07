# Next Execution Steps — Commit/Push Dashboard Polish, Redeploy Render & Complete SEED Submission

## Current Verified Baseline
- **GitHub (`origin/main`):** Pushed through `991c93e` (`f4f3628` M1–M9 + `5c44f24` Neon DB wiring + `991c93e` Neon SDK/skills).
- **Neon Free Postgres (`cold-base-48274805` / `production`):** Live and wired via `DATABASE_URL` (`-pooler`) & `DATABASE_URL_UNPOOLED`.
- **Render Free Web Service (`https://agentforge-q7sc.onrender.com`):** Live on baseline `991c93e` (`/health`, `/ready`, `/dashboard`, and Streamable HTTP `/mcp` with all 8 tools verified).
- **Local Uncommitted Polish (`Improvements A–D`):** Safe partial-task retry (`POST /api/tasks/{job_id}/retry`), provider failure diagnostics & cooldown UX, `SOURCED`/`COMPUTED`/`REASONED` evidence labels, collapsible/filterable Execution Trace, and **Try a Demo Task** judge experience are implemented and verified locally (`ruff`, `mypy`, offline/dashboard `pytest`, `node --check`, JS DOM verification, `npm run build`).

---

## Exact Next Actions (Manual User Execution Required)

1. **Review & Push Local Dashboard Polish (No Secrets Committed):**
   ```powershell
   cd C:\Projects\agentforge
   git status
   git check-ignore -v .env .venv agentforge.db
   git add -A
   git commit -m "Dashboard polish: partial-task retry, evidence labels, trace filters, judge demo & docs"
   git push origin main
   ```
   Wait for GitHub Actions CI (`ruff`, `mypy`, offline `pytest`, Docker build) to go green.

2. **Redeploy & Verify Live on Render Free (`https://agentforge-q7sc.onrender.com`):**
   - Trigger or confirm automatic Render deploy of the new `main` commit.
   - Open `https://agentforge-q7sc.onrender.com/health` (`200 ok`) and `/ready` (`database: ok`).
   - Open `https://agentforge-q7sc.onrender.com/dashboard` and run the prefilled **Try a Demo Task** prompt (Multi-Agent or Paired Comparison), then confirm:
     - Results & Verified Findings distinguish `SOURCED`, `COMPUTED`, and `REASONED` cleanly.
     - Execution Trace sections collapse/filter cleanly.
     - Any failed/partial run shows categorized diagnostics and safe **Retry Failed Work / Resume Task** behavior.
   - Verify `/mcp` remains compliant: `@modelcontextprotocol/inspector --cli https://agentforge-q7sc.onrender.com/mcp --method tools/list`.

3. **Optional — Isolated Neon Test Branch Verification of `test_m8a_postgres_concurrency.py`:**
   - Only against an **isolated** Neon test branch (never `production`, because the test resets tables):
     ```powershell
     $env:AGENTFORGE_TEST_POSTGRES_URL="<isolated-test-branch-url>"
     .\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py
     ```

4. **Complete SEED Global Hackathon Submission (`AC-20`):**
   - Share repository access with `tech@seedglobaleducation.com` if private.
   - Prepare final slides/deck referencing `docs/EVALUATION_REPORT.md` & record the 3-minute live demo video (`docs/SEED_SUBMISSION_CHECKLIST.md`).
   - Submit the official Google Form and book/attend the mandatory 30-minute mentor pressure-test call.

