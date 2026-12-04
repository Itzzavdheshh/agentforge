# AgentForge — Test and Quality Report

**Latest Verified Milestone:** Stage 1 CI + Packaging Prep & Stage 6 Responsive `/dashboard` (`124 passed, 3 skipped` in Agent Subshell; `3/3` Local PG Passed in User Manual Run in `5.82s`; Wheel Static Assets Verified; Docker Desktop Daemon Inactive Locally)  
**Target Directory:** `C:\Projects\agentforge` (`Python 3.12.10`)

---

## 1. Exact Verification Commands Executed (Stage 1 + Stage 6 Closure)

### Agent Subshell Verification Run
| Check | Exact Command | Exit Code | Result Summary |
| :--- | :--- | :--- | :--- |
| **Lint / Format** | `.\.venv\Scripts\ruff.exe check .` | `0` | `All checks passed!` |
| **Package Type Check (`src`)** | `.\.venv\Scripts\mypy.exe src/agentforge` | `0` | `Success: no issues found in 54 source files` |
| **Full Strict Type Check (`src` + `tests`)** | `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 74 source files` |
| **Full Test Suite (M1–M9 + Dashboard Incl. Real MCP Client & Live Gemini)** | `.\.venv\Scripts\pytest.exe -v` | `0` | **`124 passed`** (`0 failed`, **`3 skipped`** live PostgreSQL tests — `AGENTFORGE_TEST_POSTGRES_URL` unset in agent shell / `.env`) |
| **Wheel Static Asset Check** | `python -m pip wheel --no-deps .` | `0` | Built wheel verified containing `dashboard.html`, `dashboard.css`, `dashboard.js` (`3/3`) |
| **Live Gemini Free-Tier Benchmark & Calibration Run** | `.\.venv\Scripts\python.exe -m agentforge.evaluation --provider gemini --pace-seconds 4.3` | `0` | `12/15` Team vs `12/15` Baseline (`57` verified vs `0`, `6–4–5` blind judge, `TP=8, FP=0, TN=8, FN=0`, `5/5` sealed probes) -> saved in [docs/EVALUATION_REPORT.md](file:///C:/Projects/agentforge/docs/EVALUATION_REPORT.md) |
| **M8A Zero-Cost Memory Measure** | `create_app()` Python RSS via `GetProcessMemoryInfo` | `0` | `RSS_MB=121.09` (`PRIVATE_MB=104.31`), well inside Render Free `512 MB RAM` |
| **Isolated PostgreSQL Gate Suite (Agent Subshell)** | `.\.venv\Scripts\pytest.exe -v tests/integration/test_m8a_postgres_concurrency.py` | `0` | **`0 executed, 3 skipped`** (`PROC_SET=False`, `SETTINGS_SET=False`) |
| **Git Ignore Check** | `git check-ignore -v .env .venv agentforge.db` | `0` | `.gitignore:7:.env`, `.gitignore:2:.venv/`, `.gitignore:26:*.db` |
| **Git Status** | `git status --short` | `0` | Clean untracked source, config, migration, packaging, and documentation files only; zero commits |

### User Manual Terminal Run Against Isolated Local PostgreSQL 18 (`127.0.0.1:5432` / `agentforge_m8a_test` / `agentforge_test_role`)
| Check | Exact Command | Result Summary |
| :--- | :--- | :--- |
| **Isolated PostgreSQL 18 Gate Suite** | `pytest -v tests/integration/test_m8a_postgres_concurrency.py` | **`3 passed, 0 failed, 0 skipped, in 5.82s`** (**LIVE POSTGRESQL VERIFIED — User Manual Run**) |

---

## 2. Pytest Breakdown (124 Passed, 0 Failed, 3 Skipped)

### M1 + M7 Transport & Contract Suite (`11 / 11 Passed` + `6 / 6 Unit`)
- `tests/unit/test_config_and_redaction.py`: `6 / 6` passed.
- `tests/mcp_contract/test_streamable_http_mcp.py`: `11 / 11` passed (`ping`, `server_info`, `run_task`, `get_task_status`, `get_task_result`, `get_task_trace`, `run_single_agent`, `compare_runs` listed over real Python `mcp` `Client`, Host `421`, Origin `403`, body size `413`, no `307`).

### M2 Regression + Live Gemini Verification (`14 / 14 Passed`)
- `tests/unit/test_m2_logging_and_dialect_sql.py`: `3 / 3` passed.
- `tests/integration/test_m2_migrations_and_budgets.py`: `6 / 6` passed.
- `tests/integration/test_m2_crash_recovery_and_gemini.py`: `5 / 5` passed including live `gemini-3.5-flash-lite` smoke check.

