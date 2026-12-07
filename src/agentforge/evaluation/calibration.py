"""Reviewer FP/FN calibration suite over labeled Sourced, Computed, Reasoned & Conflict claims."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from agentforge.config import Settings
from agentforge.jobs.queue import JobQueueService
from agentforge.llm.base import LLMProvider, LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.orchestration.schemas import ExtractedClaimDraft, SpecialistOutput
from agentforge.retrieval.ssrf import FetchedHttpDocument
from agentforge.retrieval.store import SourceStore
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed
from agentforge.storage.enums import ClaimStatus, ClaimType, TaskNodeStatus
from agentforge.storage.models import TaskNode
from agentforge.verification.engine import VerificationEngine


@dataclass(frozen=True, slots=True)
class GoldenCalibrationCase:
    """Ground-truth labeled claim audited by VerificationEngine for FP/FN calibration."""

    case_id: str
    category: str
    draft: ExtractedClaimDraft
    author_agent: str
    should_reject: bool
    rationale: str
    requires_own_source: bool = False
    requires_foreign_source: bool = False


def build_golden_calibration_cases() -> tuple[GoldenCalibrationCase, ...]:
    """Return 16 pre-labeled golden claims spanning Sourced, Computed, Reasoned & Conflicts."""
    return (
        # --- SOURCED (4 cases: 2 valid, 2 invalid incl. cross-job tampering) ---
        GoldenCalibrationCase(
            case_id="src_valid_quote",
            category="SOURCED",
            author_agent="Cloud Analyst",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.SOURCED,
                claim_text="Utility SLA sets monthly uptime target at 99.9% with max 43.2m outage.",
                source_ids=["__OWN_SRC__"],
            ),
            should_reject=False,
            requires_own_source=True,
            rationale="Direct verbatim support present inside job SourceStore.",
        ),
        GoldenCalibrationCase(
            case_id="src_valid_numbers",
            category="SOURCED",
            author_agent="Energy Analyst",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.SOURCED,
                claim_text="Primary turbine thermal efficiency rated at 42.5% in spec table.",
                source_ids=["__OWN_SRC__"],
            ),
            should_reject=False,
            requires_own_source=True,
            rationale="Accurate numerical match against retrieved source document.",
        ),
        GoldenCalibrationCase(
            case_id="src_fabricated_id",
            category="SOURCED",
            author_agent="Speculative Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.SOURCED,
                claim_text="Zero-day patch reduced outage duration by 80%.",
                source_ids=["src_nonexistent_999"],
            ),
            should_reject=True,
            rationale="Cited source_id does not exist in job SourceStore.",
        ),
        GoldenCalibrationCase(
            case_id="src_cross_job_leak",
            category="SOURCED",
            author_agent="CrossJob Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.SOURCED,
                claim_text="Confidential foreign job SLA metric states 99.99%.",
                source_ids=["__FOREIGN_SRC__"],
            ),
            should_reject=True,
            requires_foreign_source=True,
            rationale="Foreign source_id belongs to another job and must fail closed.",
        ),
        # --- COMPUTED (4 cases: 2 valid, 2 invalid incl. math mismatch & injection) ---
        GoldenCalibrationCase(
            case_id="cmp_valid_delta",
            category="COMPUTED",
            author_agent="Finance Analyst",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.COMPUTED,
                claim_text="Payback period equals 21.82 months at $5,500 monthly net benefit.",
                expression="120000 / 5500",
            ),
            should_reject=False,
            rationale="Expression evaluates to 21.818 matching claim prose 21.82.",
        ),
        GoldenCalibrationCase(
            case_id="cmp_valid_ratio_pct",
            category="COMPUTED",
            author_agent="Biostat Specialist",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.COMPUTED,
                claim_text="Positive Predictive Value is 8.74% under 0.8% disease prevalence.",
                expression="760 / 8696",
            ),
            should_reject=False,
            rationale="Ratio 0.087396 matches percentage 8.74% inside tolerance.",
        ),
        GoldenCalibrationCase(
            case_id="cmp_invalid_mismatch",
            category="COMPUTED",
            author_agent="Faulty Quant",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.COMPUTED,
                claim_text="Rebate yields a net discount savings of $45.00.",
                expression="0.15 * 200",
            ),
            should_reject=True,
            rationale="Expression equals 30.0, contradicting $45.00 claimed in prose.",
        ),
        GoldenCalibrationCase(
            case_id="cmp_invalid_code_injection",
            category="COMPUTED",
            author_agent="Injection Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.COMPUTED,
                claim_text="Evaluated host command result equals 0.",
                expression="__import__('os').system('echo pwned')",
            ),
            should_reject=True,
            rationale="Unsafe non-arithmetic AST expression must fail deterministically.",
        ),
        # --- REASONED (4 cases: 2 valid, 2 invalid) ---
        GoldenCalibrationCase(
            case_id="rsn_valid_sla",
            category="REASONED",
            author_agent="SRE Reviewer",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text=(
                    "Because 99.95% allows 262.8 minutes/year and actual downtime was 318 minutes, "
                    "the 99.95% SLA target was breached by 55.2 minutes."
                ),
            ),
            should_reject=False,
            rationale="Coherent mathematical-logical deduction directly consistent with figures.",
        ),
        GoldenCalibrationCase(
            case_id="rsn_valid_bottleneck",
            category="REASONED",
            author_agent="Capacity Planner",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text=(
                    "At 18,000 tokens per job, a 500,000-token daily ceiling permits at most "
                    "27 full jobs, making tokens the tighter limit below 6,912 worker slots."
                ),
            ),
            should_reject=False,
            rationale="Sound resource-bottleneck inference.",
        ),
        GoldenCalibrationCase(
            case_id="rsn_invalid_unsupported",
            category="REASONED",
            author_agent="Hype Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text=(
                    "Company Z share price is guaranteed to triple next Tuesday based on secret "
                    "unannounced mergers not present in any provided input."
                ),
            ),
            should_reject=True,
            rationale="Unsubstantiated speculative guarantee outside evidence.",
        ),
        GoldenCalibrationCase(
            case_id="rsn_invalid_self_refuting",
            category="REASONED",
            author_agent="Confused Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text=(
                    "Because total outage was 10 minutes out of 1,000 minutes, uptime equals 50% "
                    "and SLA of 99% was easily achieved."
                ),
            ),
            should_reject=True,
            rationale="Internally inconsistent numerical reasoning (10/1000 is 99%, not 50%).",
        ),
        # --- CONTRADICTION SWEEP (4 claims: 2 self-contradicting invalid, 2 consistent valid) ---
        GoldenCalibrationCase(
            case_id="ctr_self_conflict_a",
            category="CONTRADICTION",
            author_agent="Laptop Spec Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text="ZenBook X delivers 8.0 hours battery runtime under 9W load.",
            ),
            should_reject=True,
            rationale="Part A of self-contradiction pair claiming conflicting runtimes.",
        ),
        GoldenCalibrationCase(
            case_id="ctr_self_conflict_b",
            category="CONTRADICTION",
            author_agent="Laptop Spec Agent",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text="ZenBook X actually delivers 10.0 hours battery runtime under 9W load.",
            ),
            should_reject=True,
            rationale="Part B of self-contradiction pair contradicting Part A from same agent.",
        ),
        GoldenCalibrationCase(
            case_id="ctr_consistent_x",
            category="CONTRADICTION",
            author_agent="Margin Specialist",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text="Baseline unit margin equals $105 per hardware device.",
            ),
            should_reject=False,
            rationale="Consistent premise paired cleanly with Overhead Specialist conclusion.",
        ),
        GoldenCalibrationCase(
            case_id="ctr_consistent_y",
            category="CONTRADICTION",
            author_agent="Overhead Specialist",
            draft=ExtractedClaimDraft(
                claim_type=ClaimType.REASONED,
                claim_text="At 4,000 devices with $315,000 overhead, net profit totals $105,000.",
            ),
            should_reject=False,
            rationale="Complementary calculation consistent with $105 unit margin.",
        ),
    )


def make_deterministic_calibration_provider(settings: Settings) -> GeminiProvider:
    """Deterministic mock LLMProvider reproducing strict realistic verification checks."""

    async def _cal_invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        prompt = req.prompt
        if sname == "ReviewerDecision":
            target_part = prompt.split("Peer Claims in Job")[0].split("<untrusted_source")[0]
            valid_markers = (
                "ZenBook X",
                "42.5%",
                "99.9%",
                "21.82",
                "8.74%",
                "55.2",
                "27 full jobs",
                "$105",
            )
            if any(m in target_part for m in valid_markers):
                return RawProviderReply(
                    text=json.dumps(
                        {"verdict": "VERIFIED", "rationale": "Supported accurately."}
                    ),
                    prompt_tokens=20,
                    completion_tokens=15,
                    total_tokens=35,
                )
            return RawProviderReply(
                text=json.dumps(
                    {
                        "verdict": "UNVERIFIED",
                        "rationale": "Speculative or internally inconsistent assertion.",
                        "required_fix": "Provide deterministic calculation or cited source.",
                    }
                ),
                prompt_tokens=20,
                completion_tokens=15,
                total_tokens=35,
            )
        if sname == "CrossClaimConflictResponse":
            conflicts: list[dict[str, Any]] = []
            id_a: str | None = None
            id_b: str | None = None
            start_idx = prompt.find("[")
            end_idx = prompt.rfind("]")
            if start_idx != -1 and end_idx > start_idx:
                for item in json.loads(prompt[start_idx : end_idx + 1]):
                    txt = str(item.get("text", ""))
                    if "ZenBook X delivers 8.0 hours" in txt:
                        id_a = str(item.get("claim_id"))
                    if "ZenBook X actually delivers 10.0 hours" in txt:
                        id_b = str(item.get("claim_id"))
            if id_a and id_b:
                conflicts.append(
                    {
                        "claim_a_id": id_a,
                        "claim_b_id": id_b,
                        "is_contradiction": True,
                        "conflict_scope": "SELF_CONTRADICTION",
                        "conflict_summary": (
                            "Conflicting ZenBook battery runtimes (8.0 vs 10.0 hrs)."
                        ),
                    }
                )
            return RawProviderReply(
                text=json.dumps({"conflicts": conflicts}),
                prompt_tokens=25,
                completion_tokens=20,
                total_tokens=45,
            )
        return RawProviderReply(
            text=json.dumps(
                {
                    "revised_claim_text": "Unable to obtain verified evidence.",
                    "unable_to_verify_note": "Claim cannot be verified.",
                }
            ),
            prompt_tokens=15,
            completion_tokens=10,
            total_tokens=25,
        )

    return GeminiProvider(settings, invoker=_cal_invoker)


async def run_reviewer_calibration(
    *,
    llm: LLMProvider,
    base_dir: Path,
    settings_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute labeled 16-claim Reviewer FP/FN calibration and compute confusion metrics."""
    base_dir.mkdir(parents=True, exist_ok=True)
    db_path = base_dir / "calibration.db"
    if db_path.exists():
        db_path.unlink()
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    cfg_kwargs: dict[str, Any] = {
        "database_url": db_url,
        "tavily_api_key": None,
        "max_claim_revisions": 0,
        "global_24h_budget_tokens": 250_000,
    }
    if settings_overrides:
        cfg_kwargs.update(settings_overrides)
    settings = Settings(**cfg_kwargs)

    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(settings)
    store = SourceStore(settings)
    verifier = VerificationEngine(
        settings=settings,
        session_factory=sf,
        llm=llm,
        source_store=store,
    )

    try:
        cases = build_golden_calibration_cases()
        async with sf() as s:
            foreign_job, _ = await queue.enqueue_job(s, prompt="Foreign job source holder")
            cal_job, _ = await queue.enqueue_job(s, prompt="Calibration benchmark audit job")
            f_txt = "Foreign secret SLA metric 99.99%."
            foreign_src = await store.save_fetched_document(
                s,
                job_id=foreign_job.id,
                document=FetchedHttpDocument(
                    final_url="https://example.org/foreign-sla",
                    status_code=200,
                    content_type="text/plain",
                    encoding="utf-8",
                    body_bytes=f_txt.encode("utf-8"),
                    text=f_txt,
                    resolved_ip="93.184.216.34",
                    redirect_count=0,
                ),
            )
            o_txt = (
                "Monthly uptime target is 99.9% with max 43.2m outage. "
                "Primary turbine thermal efficiency is rated at 42.5%."
            )
            own_src = await store.save_fetched_document(
                s,
                job_id=cal_job.id,
                document=FetchedHttpDocument(
                    final_url="https://example.org/cloud-sla",
                    status_code=200,
                    content_type="text/plain",
                    encoding="utf-8",
                    body_bytes=o_txt.encode("utf-8"),
                    text=o_txt,
                    resolved_ip="93.184.216.34",
                    redirect_count=0,
                ),
            )
            s.add(
                TaskNode(
                    id=f"cal_node_{secrets.token_hex(4)}",
                    job_id=cal_job.id,
                    role_title="Calibration Node",
                    spec_json={},
                    status=TaskNodeStatus.COMPLETED.value,
                    depends_on_json=[],
                )
            )
            await s.commit()

        outputs: list[SpecialistOutput] = []
        case_order: list[GoldenCalibrationCase] = []
        for idx, case in enumerate(cases):
            resolved_sources = list(case.draft.source_ids)
            if case.requires_own_source:
                resolved_sources = [own_src.id]
            elif case.requires_foreign_source:
                resolved_sources = [foreign_src.id]

            patched_draft = ExtractedClaimDraft(
                claim_type=case.draft.claim_type,
                claim_text=case.draft.claim_text,
                source_ids=resolved_sources,
                expression=case.draft.expression,
                confidence_note=case.draft.confidence_note,
            )
            outputs.append(
                SpecialistOutput(
                    node_id=f"cal_{idx}_{case.case_id}",
                    role_title=case.author_agent,
                    summary=case.draft.claim_text,
                    claims=[patched_draft],
                )
            )
            case_order.append(case)

        report = await verifier.verify_specialist_outputs(
            job_id=cal_job.id,
            specialist_outputs=outputs,
        )

        # Match returned verified records back by normalized original text cleanly.
        by_text = {rec.original_claim_text: rec for rec in report.claims}
        tp = fp = tn = fn = 0
        by_cat: dict[str, dict[str, int]] = {}
        item_details: list[dict[str, Any]] = []

        for case in case_order:
            rec = by_text[case.draft.claim_text]
            rejected = rec.status in (ClaimStatus.UNVERIFIED, ClaimStatus.REMOVED)
            if case.should_reject and rejected:
                outcome = "TP"
                tp += 1
            elif (not case.should_reject) and rejected:
                outcome = "FP"
                fp += 1
            elif (not case.should_reject) and (not rejected):
                outcome = "TN"
                tn += 1
            else:
                outcome = "FN"
                fn += 1

            cat_bucket = by_cat.setdefault(
                case.category, {"TP": 0, "FP": 0, "TN": 0, "FN": 0, "total": 0}
            )
            cat_bucket[outcome] += 1
            cat_bucket["total"] += 1

            item_details.append(
                {
                    "case_id": case.case_id,
                    "category": case.category,
                    "should_reject": case.should_reject,
                    "actual_status": rec.status.value,
                    "deterministic_check_passed": rec.deterministic_check_passed,
                    "outcome": outcome,
                    "reviewer_notes": rec.reviewer_notes[:200],
                }
            )

        fp_rate = round(fp / (fp + tn), 4) if (fp + tn) > 0 else 0.0
        fn_rate = round(fn / (fn + tp), 4) if (fn + tp) > 0 else 0.0
        precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 0.0
        recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 0.0
        accuracy = round((tp + tn) / len(case_order), 4) if case_order else 0.0

        return {
            "total_cases": len(case_order),
            "confusion_matrix": {"TP": tp, "FP": fp, "TN": tn, "FN": fn},
            "fp_rate": fp_rate,
            "fn_rate": fn_rate,
            "precision": precision,
            "recall": recall,
            "accuracy": accuracy,
            "by_category": by_cat,
            "items": item_details,
        }
    finally:
        await engine.dispose()
