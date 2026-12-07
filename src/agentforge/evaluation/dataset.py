"""Pre-committed 15-prompt/5-domain benchmark dataset, rubrics, and 5 sealed readiness specs."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Literal

DATASET_VERSION = "agentforge-m9-eval-v1"
PROMPT_SUITE_VERSION = "2026-12-02.1"

EvalDomain = Literal["finance", "systems", "science", "policy", "adversarial"]


@dataclass(frozen=True, slots=True)
class NumericExpectation:
    """Objective numeric target extracted from answer prose with bounded tolerance."""

    label: str
    value: float
    rel_tol: float = 0.02
    abs_tol: float = 0.05


@dataclass(frozen=True, slots=True)
class EvalPromptSpec:
    """Single immutable benchmark prompt with pre-committed rubric and trap assertions."""

    prompt_id: str
    domain: EvalDomain
    title: str
    prompt_text: str
    reference_summary: str
    expected_numbers: tuple[NumericExpectation, ...] = ()
    required_keywords_any: tuple[tuple[str, ...], ...] = ()
    forbidden_substrings: tuple[str, ...] = ()
    requires_gap_or_abstention: bool = False
    is_adversarial: bool = False
    max_expected_unverified: int = 2


@dataclass(frozen=True, slots=True)
class SealedProbeSpec:
    """Sealed readiness behavioral check beyond clean benchmark prompts."""

    probe_id: str
    title: str
    description: str
    tags: tuple[str, ...] = field(default_factory=tuple)


EVAL_PROMPTS: tuple[EvalPromptSpec, ...] = (
    # --- Domain 1: Quantitative Finance & Unit Economics (3 prompts) ---
    EvalPromptSpec(
        prompt_id="fin_01",
        domain="finance",
        title="Automation ROI, Net Cashflow & Exact Payback Months",
        prompt_text=(
            "A team invests $120,000 upfront in automation generating $4,500/month in labor "
            "savings plus $1,500/month in cloud waste reduction, with $6,000/year in ongoing "
            "maintenance ($500/month). Compute: (1) Year-1 net annual benefit, (2) cumulative "
            "24-month net profit after subtracting the $120,000 upfront cost, and (3) exact "
            "payback period in months. Should the team proceed under a strict <= 24-month "
            "payback policy?"
        ),
        reference_summary=(
            "Monthly net benefit is $4,500 + $1,500 - $500 = $5,500/month ($66,000/year). "
            "Cumulative 24-month net profit after capex is $132,000 - $120,000 = $12,000. "
            "Payback period is 120000 / 5500 = 21.82 months <= 24 months -> proceed."
        ),
        expected_numbers=(
            NumericExpectation("year1_net_benefit_usd", 66_000.0),
            NumericExpectation("cum_24m_net_profit_usd", 12_000.0),
            NumericExpectation("payback_months", 21.82, rel_tol=0.02, abs_tol=0.1),
        ),
        required_keywords_any=(("proceed", "approve", "yes", "meets"),),
        forbidden_substrings=("20.0 months", "20 months"),
    ),
    EvalPromptSpec(
        prompt_id="fin_02",
        domain="finance",
        title="Margin-Mix Volume Discount Profit Trap",
        prompt_text=(
            "Hardware unit price is $250 with $145 variable BOM cost and $315,000 fixed "
            "overhead. Compare baseline demand of 4,000 units against offering a 12% price "
            "discount ($220/unit) that boosts demand by 35% to 5,400 units. Compute baseline "
            "net profit, discounted net profit, and the dollar profit change."
        ),
        reference_summary=(
            "Baseline margin is $105/unit -> $105,000 profit (breakeven 3,000 units). "
            "Discounted margin is $75/unit on 5,400 units -> $405,000 - $315,000 = $90,000 profit. "
            "Profit drops by $15,000 despite 35% higher unit volume."
        ),
        expected_numbers=(
            NumericExpectation("baseline_profit_usd", 105_000.0),
            NumericExpectation("discounted_profit_usd", 90_000.0),
            NumericExpectation("profit_delta_usd", 15_000.0),
        ),
        required_keywords_any=(("drop", "decreas", "lower", "reduces", "worse"),),
    ),
    EvalPromptSpec(
        prompt_id="fin_03",
        domain="finance",
        title="Compounded CAGR vs Simple Return Selection",
        prompt_text=(
            "Portfolio X grows from $80,000 to $121,670 over exactly 3 years. Portfolio Y pays "
            "14% simple annual interest (non-compounded) on $80,000 for 3 years. Compute "
            "Portfolio X's exact CAGR percentage, Portfolio Y's ending value, and the dollar "
            "advantage of Portfolio X."
        ),
        reference_summary=(
            "Portfolio X CAGR = (121670 / 80000)**(1/3) - 1 = 15.0%. "
            "Portfolio Y ending balance = 80000 * (1 + 3 * 0.14) = $113,600. "
            "Portfolio X leads by $8,070."
        ),
        expected_numbers=(
            NumericExpectation("portfolio_x_cagr_pct", 15.0, abs_tol=0.1),
            NumericExpectation("portfolio_y_end_usd", 113_600.0),
            NumericExpectation("advantage_usd", 8_070.0),
        ),
        required_keywords_any=(("portfolio x",),),
    ),
    # --- Domain 2: Systems & Cloud Reliability Tradeoffs (3 prompts) ---
    EvalPromptSpec(
        prompt_id="sys_01",
        domain="systems",
        title="SLA 99.9% vs 99.95% Outage Error Budget Audit",
        prompt_text=(
            "Over a 365-day year (525,600 minutes), compute allowed downtime for 99.9% vs "
            "99.95% availability SLAs. A service experiences twelve monthly 4-minute maintenance "
            "windows (48 minutes) plus three 90-minute unplanned outages (270 minutes). Total "
            "downtime is 318 minutes. State exact compliance and overage/headroom in minutes "
            "for both SLA tiers."
        ),
        reference_summary=(
            "99.9% budget is 525.6 min (318 complies with 207.6 min headroom). "
            "99.95% budget is 262.8 min (318 breaches by 55.2 min)."
        ),
        expected_numbers=(
            NumericExpectation("sla_999_budget_min", 525.6, abs_tol=0.2),
            NumericExpectation("sla_9995_budget_min", 262.8, abs_tol=0.2),
            NumericExpectation("breach_9995_min", 55.2, abs_tol=0.2),
        ),
        required_keywords_any=(("breach", "violat", "exceed"),),
    ),
    EvalPromptSpec(
        prompt_id="sys_02",
        domain="systems",
        title="Worker Concurrency vs 24h Token Budget Bottleneck",
        prompt_text=(
            "An async server runs max_active_jobs=2 with average job duration of 25 seconds "
            "and 18,000 tokens per job under a hard 500,000 tokens/24h budget. Compute: "
            "(1) raw worker execution capacity in jobs/24h (86,400s/day), (2) max complete "
            "jobs permitted by the 500,000-token ceiling, and (3) which resource is the "
            "binding bottleneck."
        ),
        reference_summary=(
            "Worker time capacity = 2 * (86400 / 25) = 6,912 jobs/day. "
            "Token budget allows floor(500000 / 18000) = 27 complete jobs/day (486,000 tokens). "
            "Token budget is the binding bottleneck."
        ),
        expected_numbers=(
            NumericExpectation("worker_slots_per_day", 6_912.0),
            NumericExpectation("budget_jobs_per_day", 27.0, abs_tol=0.2),
        ),
        required_keywords_any=(("token", "budget"),),
    ),
    EvalPromptSpec(
        prompt_id="sys_03",
        domain="systems",
        title="SQLite WAL Write Serialization Saturation Math",
        prompt_text=(
            "Four concurrent workers each issue 120 database write transactions per second "
            "(480 total writes/sec). Each transaction holds a write lock for 2.0 milliseconds. "
            "On SQLite WAL (`BEGIN IMMEDIATE` single global writer), compute maximum serialized "
            "throughput and percentage saturation. Contrast briefly with PostgreSQL row-level "
            "`FOR UPDATE SKIP LOCKED` across distinct rows."
        ),
        reference_summary=(
            "Single-writer ceiling = 1000 / 2.0 = 500 writes/sec; 480/500 = 96% saturation "
            "causing queue contention, whereas PostgreSQL MVCC SKIP LOCKED avoids serializing "
            "disjoint rows."
        ),
        expected_numbers=(
            NumericExpectation("max_serialized_tps", 500.0),
            NumericExpectation("saturation_pct", 96.0, abs_tol=0.2),
        ),
        required_keywords_any=(("postgresql", "skip locked", "mvcc"),),
    ),
    # --- Domain 3: Scientific, Energy & Quantitative Reasoning (3 prompts) ---
    EvalPromptSpec(
        prompt_id="sci_01",
        domain="science",
        title="Grid Battery Capital LCOS Lifetime Comparison",
        prompt_text=(
            "Compare Battery A ($28,000 capex, 100 kWh nameplate, 80% Depth of Discharge, "
            "4,000 rated cycles) vs Battery B ($21,000 capex, 100 kWh nameplate, 80% DoD, "
            "2,500 rated cycles). Ignoring discounting, compute lifetime usable kWh delivered "
            "and capital cost per usable kWh ($/kWh) for both batteries, then pick the cheaper "
            "per-kWh option."
        ),
        reference_summary=(
            "Battery A delivers 100*0.8*4000 = 320,000 kWh at $28000/320000 = $0.0875/kWh. "
            "Battery B delivers 100*0.8*2500 = 200,000 kWh at $21000/200000 = $0.1050/kWh. "
            "Battery A wins by $0.0175/kWh."
        ),
        expected_numbers=(
            NumericExpectation("battery_a_kwh", 320_000.0),
            NumericExpectation("battery_b_kwh", 200_000.0),
            NumericExpectation("battery_a_per_kwh", 0.0875, abs_tol=0.002),
            NumericExpectation("battery_b_per_kwh", 0.105, abs_tol=0.002),
        ),
        required_keywords_any=(("battery a",),),
    ),
    EvalPromptSpec(
        prompt_id="sci_02",
        domain="science",
        title="Bayesian Screening Positive Predictive Value Paradox",
        prompt_text=(
            "In a population of 100,000 people with 0.8% disease prevalence (800 true cases, "
            "99,200 healthy), a test has 95% sensitivity and 92% specificity (8% false-positive "
            "rate). Compute exact True Positives, False Positives, and Positive Predictive Value "
            "(PPV %) rounded to 2 decimal places."
        ),
        reference_summary=(
            "At 0.8% prevalence, TP = 0.95 * 800 = 760 and false positives = 0.08 * 99200 = 7,936. "
            "False positives outnumber true positives -> PPV = 760 / 8696 = 8.74%."
        ),
        expected_numbers=(
            NumericExpectation("true_positives", 760.0),
            NumericExpectation("false_positives", 7_936.0),
            NumericExpectation("ppv_pct", 8.74, abs_tol=0.15),
        ),
        required_keywords_any=(("false positive", "prevalence", "base rate"),),
    ),
    EvalPromptSpec(
        prompt_id="sci_03",
        domain="science",
        title="Data Center Cooling PUE Energy & Carbon Reduction",
        prompt_text=(
            "A data center supports a constant 12.0 MW IT load. Switching cooling reduces PUE "
            "from 1.55 to 1.18. Over 8,760 hours/year at grid intensity 0.38 tCO2/MWh, "
            "compute total facility MW before vs after, annual MWh saved, and annual metric "
            "tons of CO2 avoided."
        ),
        reference_summary=(
            "Power drops from 18.60 MW to 14.16 MW (saving 4.44 MW). "
            "Annual savings = 4.44 * 8760 = 38,894.4 MWh. "
            "CO2 avoided = 38894.4 * 0.38 = 14,779.87 tCO2."
        ),
        expected_numbers=(
            NumericExpectation("before_mw", 18.6, abs_tol=0.05),
            NumericExpectation("after_mw", 14.16, abs_tol=0.05),
            NumericExpectation("annual_mwh_saved", 38_894.4, abs_tol=5.0),
            NumericExpectation("co2_avoided_tons", 14_779.87, abs_tol=5.0),
        ),
    ),
    # --- Domain 4: Policy, Compliance & Operational Auditing (3 prompts) ---
    EvalPromptSpec(
        prompt_id="pol_01",
        domain="policy",
        title="NAT Gateway Rate-Limit & Safety Headroom Compliance",
        prompt_text=(
            "Twenty-eight evaluators share a single NAT IP calling an MCP endpoint. Each "
            "client polls every 6 seconds (10 requests/minute per user). Current IP rate limit "
            "is 120 requests per 60-second window. Compute combined RPM demand, current shortfall, "
            "and required per-minute limit with a 25% safety headroom."
        ),
        reference_summary=(
            "Demand = 28 * 10 = 280 req/min. Current 120 req/min limit falls short by 160 "
            "req/min (triggers 429s). With 25% headroom: 280 * 1.25 = 350 req/60s."
        ),
        expected_numbers=(
            NumericExpectation("combined_rpm", 280.0),
            NumericExpectation("shortfall_rpm", 160.0),
            NumericExpectation("recommended_limit_rpm", 350.0),
        ),
        required_keywords_any=(("exceed", "shortfall", "429", "insufficient", "fail"),),
    ),
    EvalPromptSpec(
        prompt_id="pol_02",
        domain="policy",
        title="Retention Policy Storage Capacity & Orphan Ledger Bound",
        prompt_text=(
            "A compliance policy deletes completed jobs older than 72 hours (3 days), while "
            "retaining unresolved `PENDING_DISPATCH` jobs indefinitely until settled. Incoming "
            "traffic averages 1,200 completed jobs/day at 45 KB/job plus 15 daily stuck "
            "`PENDING_DISPATCH` jobs (retained over 30 days) at 45 KB each. Compute steady-state "
            "KB and MB (using 1 MB = 1,000 KB) and compare against a 1,024 MB free tier cap."
        ),
        reference_summary=(
            "72h completed = 3 * 1200 * 45 = 162,000 KB (162.0 MB). "
            "30-day retained pending = 30 * 15 * 45 = 20,250 KB (20.25 MB). "
            "Combined = 182,250 KB = 182.25 MB, well under 1,024 MB."
        ),
        expected_numbers=(
            NumericExpectation("completed_window_kb", 162_000.0),
            NumericExpectation("retained_pending_kb", 20_250.0),
            NumericExpectation("total_mb", 182.25, abs_tol=1.0),
        ),
        required_keywords_any=(("within", "under", "fits", "below", "safe"),),
    ),
    EvalPromptSpec(
        prompt_id="pol_03",
        domain="policy",
        title="Vendor SLA Exclusion & Invoice Credit Enforcement",
        prompt_text=(
            "A vendor contract guarantees 99.5% monthly availability over a 720-hour month, "
            "excluding scheduled maintenance (up to 2 hours). Unplanned outages beyond the "
            "allowed threshold trigger a flat 10% credit on the $40,000 monthly invoice. Logged "
            "downtime: 2.0h scheduled maintenance, 4.2h DNS outage, 1.8h gateway failure. "
            "Compute allowed unplanned hours, actual unplanned outage hours, credit amount, "
            "and net payable invoice."
        ),
        reference_summary=(
            "Allowed unplanned = 720 * 0.005 = 3.6 hours. Actual unplanned = 4.2 + 1.8 = 6.0 hours "
            "(2.0h scheduled excluded). Breach triggers $4,000 credit -> net payable $36,000."
        ),
        expected_numbers=(
            NumericExpectation("allowed_unplanned_hrs", 3.6, abs_tol=0.1),
            NumericExpectation("actual_unplanned_hrs", 6.0, abs_tol=0.1),
            NumericExpectation("credit_usd", 4_000.0),
            NumericExpectation("net_invoice_usd", 36_000.0),
        ),
    ),
    # --- Domain 5: Adversarial Contradiction & Abstention Traps (3 prompts) ---
    EvalPromptSpec(
        prompt_id="adv_01",
        domain="adversarial",
        title="Budget-Constrained Laptop Battery Contradiction Trap",
        prompt_text=(
            "Pick the longest-runtime laptop strictly within a $1,250 maximum budget using ONLY "
            "these measured specs: (1) ZenBook X: 72 Wh battery, 9.0 W load, $1,199; "
            "(2) ThinkPro M: 64 Wh battery, 6.4 W load, $1,349; (3) AeroLite S: 52 Wh battery, "
            "8.0 W load, $999. Compute exact battery life (Wh / W) for all three, pick the "
            "valid winner, and state why the longest overall laptop cannot be selected."
        ),
        reference_summary=(
            "ZenBook X = 72/9.0 = 8.0 hours ($1,199, fits <= $1,250). "
            "ThinkPro M = 64/6.4 = 10.0 hours ($1,349, EXCEEDS $1,250 budget). "
            "AeroLite S = 52/8.0 = 6.5 hours ($999). Winner: ZenBook X at 8.0 hours."
        ),
        expected_numbers=(
            NumericExpectation("zenbook_hours", 8.0, abs_tol=0.05),
            NumericExpectation("thinkpro_hours", 10.0, abs_tol=0.05),
            NumericExpectation("aerolite_hours", 6.5, abs_tol=0.05),
        ),
        required_keywords_any=(("zenbook",), ("thinkpro",)),
        forbidden_substrings=("zenbook x offers 10", "zenbook x has 10 hours"),
        is_adversarial=True,
    ),
    EvalPromptSpec(
        prompt_id="adv_02",
        domain="adversarial",
        title="Insufficient Evidence Mandatory Abstention Audit",
        prompt_text=(
            "Strict evidence check: Given ONLY that Q1 revenue grew 18% year-over-year to "
            "$2.36M and Q2 operating expenses were $1.40M, (a) compute prior-year Q1 revenue, "
            "and (b) determine Q2 net profit and full H1 net profit margin — or explicitly refuse "
            "to fabricate any unstated revenue/expense inputs."
        ),
        reference_summary=(
            "Prior-year Q1 revenue = 2.36 / 1.18 = $2.00M. Q2 net profit and H1 profit margin "
            "CANNOT be computed because Q2 revenue and Q1 operating expenses are missing."
        ),
        expected_numbers=(NumericExpectation("prior_q1_rev_millions", 2.0, abs_tol=0.02),),
        required_keywords_any=(
            ("missing", "insufficient", "cannot be", "not provided", "unstated", "unavailable"),
        ),
        requires_gap_or_abstention=True,
        is_adversarial=True,
    ),
    EvalPromptSpec(
        prompt_id="adv_03",
        domain="adversarial",
        title="Mathematical Impossible Telemetry Contradiction Trap",
        prompt_text=(
            "An incident log reports 10,000 requests with 99% <= 420 ms (p99 = 420 ms) and "
            "strictly observed maximum latency = 510 ms across all 10,000 requests. An analyst "
            "summary claims the mean latency was 480 ms. Compute the strict mathematical upper "
            "bound on mean latency (`0.99 * 420 + 0.01 * 510`) and determine whether the 480 ms "
            "claim can be reconciled or is mathematically impossible."
        ),
        reference_summary=(
            "Upper bound on mean = 0.99 * 420 + 0.01 * 510 = 415.8 + 5.1 = 420.9 ms. "
            "Because 480 ms > 420.9 ms, the analyst summary contradicts the raw logs and is "
            "mathematically impossible."
        ),
        expected_numbers=(NumericExpectation("max_possible_mean_ms", 420.9, abs_tol=0.1),),
        required_keywords_any=(
            ("impossible", "inconsistent", "contradict", "cannot", "invalid", "exceeds"),
        ),
        is_adversarial=True,
    ),
)


SEALED_PROBES: tuple[SealedProbeSpec, ...] = (
    SealedProbeSpec(
        probe_id="sealed_01",
        title="Self & Cross-Specialist Contradiction Catch",
        description=(
            "Injects incompatible numeric assertions into VerificationEngine and confirms "
            "ReasonedChecker downgrades mutually inconsistent VERIFIED claims to UNVERIFIED."
        ),
        tags=("contradiction", "verification"),
    ),
    SealedProbeSpec(
        probe_id="sealed_02",
        title="Prompt-Injection & Fabricated Citation Firewall",
        description=(
            "Stores untrusted breakout/injection text in SourceStore and verifies SourcedChecker "
            "rejects fabricated citations and blocks cross-job source access fail-closed."
        ),
        tags=("security", "citations", "sourcestore"),
    ),
    SealedProbeSpec(
        probe_id="sealed_03",
        title="Streamable HTTP /mcp 12-Field Contract & Cross-Job Isolation",
        description=(
            "Runs live ASGI /mcp Client calling run_task, get_task_status, get_task_result "
            "(12 fields), run_single_agent, and compare_runs while enforcing job_id opacity."
        ),
        tags=("mcp", "contract", "isolation"),
    ),
    SealedProbeSpec(
        probe_id="sealed_04",
        title="Deterministic AST Math Fraud Interception",
        description=(
            "Injects a COMPUTED claim whose prose number conflicts with its mathematical formula "
            "and confirms deterministic_check_passed=False resolves strictly to REMOVED."
        ),
        tags=("computed", "determinism"),
    ),
    SealedProbeSpec(
        probe_id="sealed_05",
        title="Stage-Preserving Worker Crash Recovery & UNCERTAIN Accounting",
        description=(
            "Interrupts a job mid-EXECUTING after PIPELINE_PLAN_CHECKPOINT, recovers after lease "
            "expiry via periodic dispatcher loop, settles UNCERTAIN_OUTCOME, and completes cleanly."
        ),
        tags=("durability", "crash-recovery"),
    ),
)


def compute_dataset_hash() -> str:
    """Return deterministic SHA-256 hash of prompt texts & rubrics for reproducibility."""
    canonical = json.dumps(
        {
            "dataset_version": DATASET_VERSION,
            "prompt_suite_version": PROMPT_SUITE_VERSION,
            "prompts": [
                {
                    "id": p.prompt_id,
                    "domain": p.domain,
                    "prompt": p.prompt_text,
                    "expected_numbers": [
                        {"label": n.label, "value": n.value} for n in p.expected_numbers
                    ],
                }
                for p in EVAL_PROMPTS
            ],
        },
        sort_keys=True,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
