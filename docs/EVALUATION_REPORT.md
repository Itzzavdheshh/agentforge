# AgentForge — Milestone 9 Cross-Domain Blind Evaluation & Calibration Report

- **Generated (UTC):** `2026-12-02T12:39:48.132966+00:00`
- **Provider / Model:** `gemini` / `gemini-3.5-flash-lite`
- **Dataset / Suite Version:** `agentforge-m9-eval-v1` (`2026-12-02.1`)
- **Dataset SHA-256:** `8262be5ff0775aa520a65c1071cea3834123c1f737f3a4566ce9ed38b989ce2a`
- **Cost Basis:** estimated_cost_usd is computed from token tariffs ($0.00 billed on Free Tier)

---

## 1. Team vs. Single-Agent Outcome Table

| Measure | Multi-Agent Team (`multi_agent`) | Single-Agent Baseline (`single_agent`) |
| :--- | :--- | :--- |
| **Rubric Pass Rate** | 12/15 (80.0%) | 12/15 (80.0%) |
| **Mean Rubric Score (0–1)** | 0.8667 | 0.9550 |
| **Verified Claims** | 57 | 0 *(unverified baseline)* |
| **Unsupported / Unverified Claims** | 2 (`8` removed) | 48 |
| **Mean Latency (s)** | 52.07s (`781.1s`) | 14.99s (`224.9s`) |
| **Tokens (Total / Mean)** | 100,391 / 6692.7 | 61,236 / 4082.4 |
| **Estimated Cost USD** | `$0.094289` | `$0.041970` |
| **Partial / Failed Runs** | `1` partial / `1` failed | `0` partial / `0` failed |

## 2. Per-Domain Accuracy Breakdown (5 Domains × 3 Prompts)

| Domain | Prompts | Team Passes | Team Avg | Baseline Passes | Baseline Avg |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `finance` | 3 | 2/3 | 0.8111 | 2/3 | 0.8833 |
| `systems` | 3 | 3/3 | 1.0000 | 3/3 | 1.0000 |
| `science` | 3 | 3/3 | 1.0000 | 1/3 | 0.8917 |
| `policy` | 3 | 1/3 | 0.5222 | 3/3 | 1.0000 |
| `adversarial` | 3 | 3/3 | 1.0000 | 3/3 | 1.0000 |

## 3. Honest Failure / Tradeoff Cases (Where Team Lost or Paid Higher Cost)

- **`fin_01` (Automation ROI, Net Cashflow & Exact Payback Months)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `7091` vs `4896` tokens; `50.906s` vs `15.078s`).
- **`fin_02` (Margin-Mix Volume Discount Profit Trap)**: Lower accuracy (Team score `0.4333` vs Single `0.65`; `8555` vs `4815` tokens; `52.86s` vs `17.547s`).
- **`fin_03` (Compounded CAGR vs Simple Return Selection)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `6377` vs `4696` tokens; `53.812s` vs `17.86s`).
- **`sys_01` (SLA 99.9% vs 99.95% Outage Error Budget Audit)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `4520` vs `3679` tokens; `46.0s` vs `13.672s`).
- **`sys_02` (Worker Concurrency vs 24h Token Budget Bottleneck)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `9048` vs `3454` tokens; `69.157s` vs `13.39s`).
- **`sys_03` (SQLite WAL Write Serialization Saturation Math)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `6119` vs `3494` tokens; `47.281s` vs `13.469s`).
- **`sci_02` (Bayesian Screening Positive Predictive Value Paradox)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `4842` vs `3419` tokens; `38.157s` vs `13.234s`).
- **`pol_01` (NAT Gateway Rate-Limit & Safety Headroom Compliance)**: Lower accuracy (Team score `0.2167` vs Single `1.0`; `5774` vs `4576` tokens; `49.109s` vs `14.437s`).
- **`pol_02` (Retention Policy Storage Capacity & Orphan Ledger Bound)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `8179` vs `3677` tokens; `62.219s` vs `13.313s`).
- **`pol_03` (Vendor SLA Exclusion & Invoice Credit Enforcement)**: Lower accuracy (Team score `0.35` vs Single `1.0`; `5203` vs `4875` tokens; `34.578s` vs `17.468s`).
- **`adv_01` (Budget-Constrained Laptop Battery Contradiction Trap)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `7859` vs `4811` tokens; `64.735s` vs `17.969s`).
- **`adv_02` (Insufficient Evidence Mandatory Abstention Audit)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `6261` vs `3514` tokens; `47.282s` vs `13.719s`).
- **`adv_03` (Mathematical Impossible Telemetry Contradiction Trap)**: Higher latency & token overhead (Team score `1.0` vs Single `1.0`; `6002` vs `2266` tokens; `47.468s` vs `8.953s`).

## 4. Reviewer FP / FN Calibration Matrix

- **Cases Audited:** 16
- **Confusion Counts:** `TP=8`, `FP=0`, `TN=8`, `FN=0`
- **False Positive Rate (Valid Claim Rejected):** `0.00%`
- **False Negative Rate (Invalid Claim Leaked):** `0.00%`
- **Precision / Recall / Accuracy:** `1.0000` / `1.0000` / `1.0000`

| Category | Total | TP | FP | TN | FN |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `SOURCED` | 4 | 2 | 0 | 2 | 0 |
| `COMPUTED` | 4 | 2 | 0 | 2 | 0 |
| `REASONED` | 4 | 2 | 0 | 2 | 0 |
| `CONTRADICTION` | 4 | 2 | 0 | 2 | 0 |

## 5. Five Sealed Readiness Probes

- **`sealed_01` (Self & Cross-Specialist Contradiction Catch)** — **PASSED** (`claim_statuses=['UNVERIFIED', 'UNVERIFIED']`)
- **`sealed_02` (Prompt-Injection & Fabricated Citation Firewall)** — **PASSED** (`status=REMOVED, det=False`)
- **`sealed_03` (Streamable HTTP /mcp 12-Field Contract & Cross-Job Isolation)** — **PASSED** (`fields=12, status=COMPLETED, iso_err=True`)
- **`sealed_04` (Deterministic AST Math Fraud Interception)** — **PASSED** (`status=REMOVED`)
- **`sealed_05` (Stage-Preserving Worker Crash Recovery & UNCERTAIN Accounting)** — **PASSED** (`status=COMPLETED, attempts=2`)

## 6. Blind Pairwise Judge Summary (Anonymized Candidate X vs Y)

- **Judged Prompts:** 15 | **Team Wins:** 6 | **Single Wins:** 4 | **Ties:** 5

---

## 7. Honest Interpretation, Limitations & Post-Run Fix

- **Why the Headline Rubric Tie (`12/15` vs `12/15`) Matters:** This benchmark does **not** show universal multi-agent superiority on raw short-form answer accuracy. Single-agent `gemini-3.5-flash-lite` was faster (`14.99s` vs `52.07s` mean), cheaper in tokens (`61,236` vs `100,391`, ~`1.64x` team overhead), and scored higher on unweighted heuristic rubric mean (`0.9550` vs `0.8667`).
- **Where Multi-Agent + 3-Way Verification Provided Verified Value:**
  - Produced **`57` independently verified claims** vs `0` verified claims in the baseline (whose self-reported claims remain unverified) and intercepted/removed **`8` unsupported or flawed claims**.
  - Won cleanly on `science` (`3/3` vs `1/3` Baseline) and edged ahead **`6–4–5`** under anonymized pairwise judging (`Candidate X/Y`) alongside **`0.00%` FP / `0.00%` FN** on `16` golden calibration claims and **`5/5`** sealed readiness probes.
- **Where Multi-Agent Lost & Post-Run Remedy:**
  - `fin_02` (both arms failed strict numeric/wording phrasing; Team `0.4333`, Baseline `0.65`), `pol_01` (Team verified only a subset of policy clauses, `0.2167` vs `1.0`), and `pol_03` (`FAILED` during the live run when a specialist emitted empty `revised_claim_text=""` with `unable_to_verify_note`, tripping `ClaimRevisionDraft` `min_length=3` validation).
  - The `pol_03` blank-revision defect was subsequently fixed fail-closed in `verification/schemas.py` & `verification/engine.py` and covered by `test_blank_claim_revision_draft_fails_closed_without_crashing_job`, while Sections 1–6 above remain the unretouched historical measurement of the live Gemini run.

---

## 8. Post-M9 Audit & Dashboard Polish Note (`2026-12-07`)

- Sections 1–6 above remain untouched to preserve historical M9 evaluation integrity.
- Live deployment sanity checks on `https://agentforge-q7sc.onrender.com` (`commit 991c93e`) confirmed end-to-end MCP tool execution (`run_task` vs `run_single_agent` + `compare_runs`: `2` verified findings vs `0`, `2` unverified claims removed/avoided, `+675` tokens / `+19.48s` latency overhead), while also observing Gemini Free Tier `429 RESOURCE_EXHAUSTED` under concurrent free-tier calls (`f4q53cmUdx4JqwaN1jFuEFqvClLA8ov7`), directly motivating Dashboard Polish Improvements A–D (`ADR-019`).
