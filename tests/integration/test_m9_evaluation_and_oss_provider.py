"""Integration tests for M9 OpenAI-compatible OSS adapter, blind eval, and FP/FN calibration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr
from sqlalchemy import select

from agentforge.config import Settings, redact_secrets
from agentforge.evaluation.calibration import (
    make_deterministic_calibration_provider,
    run_reviewer_calibration,
)
from agentforge.evaluation.dataset import (
    DATASET_VERSION,
    EVAL_PROMPTS,
    SEALED_PROBES,
    compute_dataset_hash,
)
from agentforge.evaluation.runner import (
    make_blind_pair,
    render_evaluation_markdown,
    run_full_evaluation,
    score_answer_deterministic,
)
from agentforge.jobs.queue import JobQueueService
from agentforge.llm import (
    GeminiProvider,
    OpenAICompatibleProvider,
    ProviderCallError,
    create_llm_provider,
)
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import RawProviderReply
from agentforge.orchestration.schemas import (
    ExtractedClaimDraft,
    LeadTriageResult,
    SpecialistOutput,
)
from agentforge.retrieval.store import SourceStore
from agentforge.storage.db import (
    create_db_engine,
    create_session_factory,
    ensure_schema_and_seed,
)
from agentforge.storage.enums import CallOutcome, ClaimStatus, ClaimType
from agentforge.storage.models import ProviderUsageLedger
from agentforge.verification.engine import VerificationEngine


async def test_openai_compatible_provider_http_wire_fences_and_ledger_classification(
    tmp_path: Path,
) -> None:
    """Verify HTTP transport, code-fence stripping, 502/timeout UNCERTAIN, and secrets."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'oss_wire.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)

    # Factory preserves Gemini default unless llm_provider == "openai_compatible".
    assert isinstance(create_llm_provider(Settings(database_url=db_url)), GeminiProvider)

    requests_seen: list[dict[str, Any]] = []
    attempt_counter = 0

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt_counter
        attempt_counter += 1
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "body": body,
            }
        )
        mode_tag = str(body["messages"][-1]["content"])
        if "TRIGGER_429_ONCE" in mode_tag and attempt_counter == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "0.01"},
                json={"error": {"message": "Rate limit exceeded on local/cloud OSS gateway"}},
            )
        if "TRIGGER_502" in mode_tag:
            return httpx.Response(502, text="Bad gateway upstream drop")
        if "TRIGGER_TIMEOUT" in mode_tag:
            raise httpx.ReadTimeout("Upstream generation read timed out")

        # Small open-weight models frequently wrap JSON inside markdown code fences.
        fenced_payload = (
            "```json\n"
            + json.dumps(
                {
                    "complexity": "COMPLEX_MULTI_AGENT",
                    "requires_multi_agent": True,
                    "rationale": "Simulated 7B model decomposition rationale.",
                    "suggested_roles": ["Quant Specialist", "Auditor"],
                }
            )
            + "\n```"
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": fenced_payload}}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 28, "total_tokens": 70},
            },
        )

    transport = httpx.MockTransport(_mock_handler)
    oss_settings = Settings(
        database_url=db_url,
        llm_provider="openai_compatible",
        oss_base_url="http://127.0.0.1:11434/v1/",
        oss_model="qwen2.5:7b-instruct",
        oss_api_key=SecretStr("gsk_fake_test_key_should_be_redacted_123456"),
        oss_max_retries=1,
        gemini_retry_base_delay_seconds=0.01,
        global_24h_budget_tokens=100_000,
    )
    assert isinstance(create_llm_provider(oss_settings), OpenAICompatibleProvider)
    assert "[REDACTED_SECRET]" in redact_secrets(
        "leaked gsk_fake_test_key_should_be_redacted_123456", oss_settings.active_secrets()
    )
    assert "[REDACTED_GROQ_KEY]" in redact_secrets(
        "leaked gsk_fake_test_key_should_be_redacted_123456", []
    )

    async def _noop_sleep(_sec: float) -> None:
        return None

    provider = OpenAICompatibleProvider(oss_settings, transport=transport, sleep_fn=_noop_sleep)
    health = await provider.health_check()
    assert health.healthy is True
    assert health.model == "qwen2.5:7b-instruct"

    queue = JobQueueService(oss_settings)
    try:
        # 1. Verify 429 retry + markdown fence JSON extraction + ledger reconciliation.
        async with sf() as s:
            j1, _ = await queue.enqueue_job(s, prompt="OSS 429 + code fence")
            resp = await provider.complete_structured(
                s,
                job_id=j1.id,
                task_id=None,
                request=LLMRequest(prompt="TRIGGER_429_ONCE triage", max_output_tokens=200),
                response_schema=LeadTriageResult,
            )
            assert resp.provider == "openai_compatible"
            assert resp.model == "qwen2.5:7b-instruct"
            assert resp.parsed is not None
            assert resp.parsed.requires_multi_agent is True
            assert resp.total_tokens == 70
            assert len(requests_seen) == 2
            assert requests_seen[0]["url"] == "http://127.0.0.1:11434/v1/chat/completions"
            assert (
                requests_seen[0]["auth"]
                == "Bearer gsk_fake_test_key_should_be_redacted_123456"
            )

            rows = (
                await s.execute(
                    select(ProviderUsageLedger)
                    .where(ProviderUsageLedger.job_id == j1.id)
                    .order_by(ProviderUsageLedger.created_at.asc())
                )
            ).scalars().all()
            assert [r.outcome for r in rows] == [
                CallOutcome.RATE_LIMITED.value,
                CallOutcome.SUCCEEDED.value,
            ]
            assert rows[0].reserved_tokens == 0 and rows[0].actual_tokens == 0

        # 2. Ambiguous 502 and ReadTimeout NEVER auto-retry and settle UNCERTAIN.
        for marker, exp_outcome in (
            ("TRIGGER_502", CallOutcome.UNCERTAIN_OUTCOME),
            ("TRIGGER_TIMEOUT", CallOutcome.TIMEOUT_UNCERTAIN),
        ):
            before_calls = len(requests_seen)
            async with sf() as s:
                jx, _ = await queue.enqueue_job(s, prompt=f"Uncertain check {marker}")
                with pytest.raises(ProviderCallError) as exc_info:
                    await provider.complete_structured(
                        s,
                        job_id=jx.id,
                        task_id=None,
                        request=LLMRequest(prompt=marker, max_output_tokens=100),
                        response_schema=LeadTriageResult,
                    )
                assert exc_info.value.outcome == exp_outcome
                assert len(requests_seen) - before_calls == 1
                led = (
                    await s.execute(
                        select(ProviderUsageLedger).where(ProviderUsageLedger.job_id == jx.id)
                    )
                ).scalars().all()
                assert len(led) == 1
                assert led[0].outcome == exp_outcome.value
                assert led[0].uncertain_tokens > 0
    finally:
        await engine.dispose()


async def test_oss_simulated_small_model_team_vs_baseline_head_to_head(
    tmp_path: Path,
) -> None:
    """Simulated Qwen2.5-7B wire mock runs Team vs Single-Agent via OpenAICompatibleProvider."""

    def _small_oss_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_txt = str(body["messages"][0]["content"]) if body.get("messages") else ""
        usr_txt = str(body["messages"][-1]["content"])

        if "LeadTriageResult" in sys_txt:
            content = json.dumps(
                {
                    "complexity": "COMPLEX_MULTI_AGENT",
                    "requires_multi_agent": True,
                    "rationale": "Check math constraints independently.",
                    "suggested_roles": ["Battery Analyst"],
                }
            )
        elif "_LeadPlanResponse" in sys_txt:
            content = json.dumps(
                {
                    "plan_summary": "Evaluate budget-constrained laptop battery runtimes.",
                    "nodes": [
                        {
                            "node_id": "calc_specs",
                            "role_title": "Hardware Spec Analyst",
                            "objective": "Compute Wh/W hours and validate <= $1,250 budget.",
                            "system_prompt": "Use evaluate_math for Wh/W ratio.",
                            "allowed_tools": ["evaluate_math"],
                            "expected_claims": ["ZenBook X lasts 8.0 hours"],
                            "depends_on": [],
                            "input_context_hints": [],
                            "max_steps": 1,
                        }
                    ],
                }
            )
        elif "standalone single-agent" in sys_txt:
            # Small OSS baseline makes classic hallucination error (confuses 10 hrs onto ZenBook).
            content = json.dumps(
                {
                    "action": "FINISH",
                    "summary": (
                        "ZenBook X fits budget at $1,199 and ThinkPro M costs $1,349. "
                        "ZenBook X offers 10 hours runtime and AeroLite S 6.5 hours."
                    ),
                    "claims": [
                        {
                            "claim_type": "REASONED",
                            "claim_text": "ZenBook X offers 10 hours runtime within budget.",
                        }
                    ],
                    "evidence_gaps": [],
                }
            )
        elif "SpecialistTurnDecision" in sys_txt:
            content = json.dumps(
                {
                    "action": "FINISH",
                    "summary": (
                        "ZenBook X: 72/9.0 = 8.0 hours ($1,199 <= $1,250). "
                        "ThinkPro M: 64/6.4 = 10.0 hours ($1,349 exceeds budget). "
                        "AeroLite S: 52/8.0 = 6.5 hours ($999). Winner: ZenBook X."
                    ),
                    "claims": [
                        {
                            "claim_type": "COMPUTED",
                            "claim_text": "ZenBook X battery runtime is 8.0 hours.",
                            "expression": "72 / 9.0",
                        },
                        {
                            "claim_type": "COMPUTED",
                            "claim_text": "ThinkPro M runtime is 10.0 hours but exceeds budget.",
                            "expression": "64 / 6.4",
                        },
                    ],
                    "evidence_gaps": [],
                }
            )
        elif "ReviewerDecision" in sys_txt:
            content = json.dumps({"verdict": "VERIFIED", "rationale": "Deterministic math passes."})
        elif "CrossClaimConflictResponse" in sys_txt:
            content = json.dumps({"conflicts": []})
        else:
            content = json.dumps(
                {
                    "executive_summary": (
                        "ZenBook X wins strictly within $1,250 at 8.0 hours "
                        "(ThinkPro M achieves 10.0 hours at $1,349; AeroLite S 6.5 hours)."
                    )
                }
            )
        assert usr_txt
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": f"```json\n{content}\n```"}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 25, "total_tokens": 55},
            },
        )

    oss_cfg = Settings(
        llm_provider="openai_compatible",
        oss_base_url="http://127.0.0.1:11434/v1",
        oss_model="qwen2.5:7b-instruct",
        global_24h_budget_tokens=200_000,
    )
    oss_llm = OpenAICompatibleProvider(oss_cfg, transport=httpx.MockTransport(_small_oss_server))
    adv_prompt = tuple(p for p in EVAL_PROMPTS if p.prompt_id == "adv_01")

    rep = await run_full_evaluation(
        llm=oss_llm,
        model_label="qwen2.5:7b-instruct (HTTP mock)",
        base_dir=tmp_path / "oss_eval",
        prompts=adv_prompt,
        run_calibration=False,
        run_sealed=False,
    )
    assert rep["summary"]["multi_agent"]["pass_count"] == 1
    # Small OSS baseline failed due to forbidden hallucination trap ("zenbook x offers 10")!
    assert rep["summary"]["single_agent"]["pass_count"] == 0
    assert "zenbook x offers 10" in rep["prompt_results"][0]["single_agent"]["forbidden_hits"]


async def test_reviewer_fp_fn_calibration_and_confusion_matrix(tmp_path: Path) -> None:
    """Verify Reviewer calibration audits all 16 golden cases with exact confusion breakdown."""
    cal_llm = make_deterministic_calibration_provider(Settings())
    rep = await run_reviewer_calibration(llm=cal_llm, base_dir=tmp_path / "cal_run")

    assert rep["total_cases"] == 16
    assert rep["confusion_matrix"] == {"TP": 8, "FP": 0, "TN": 8, "FN": 0}
    assert rep["fp_rate"] == 0.0
    assert rep["fn_rate"] == 0.0
    assert rep["precision"] == 1.0
    assert rep["recall"] == 1.0
    assert set(rep["by_category"].keys()) == {
        "SOURCED",
        "COMPUTED",
        "REASONED",
        "CONTRADICTION",
    }
    by_id = {item["case_id"]: item for item in rep["items"]}
    assert by_id["src_cross_job_leak"]["actual_status"] == "REMOVED"
    assert by_id["cmp_invalid_mismatch"]["actual_status"] == "REMOVED"
    assert by_id["cmp_invalid_code_injection"]["actual_status"] == "REMOVED"


async def test_m9_dataset_blind_pair_scoring_and_5_sealed_probes(tmp_path: Path) -> None:
    """Verify 15 prompts across 5 domains, deterministic blind scorer, report & 5 sealed probes."""
    assert DATASET_VERSION == "agentforge-m9-eval-v1"
    assert len(EVAL_PROMPTS) == 15
    domain_counts: dict[str, int] = {}
    for p in EVAL_PROMPTS:
        domain_counts[p.domain] = domain_counts.get(p.domain, 0) + 1
    assert domain_counts == {
        "finance": 3,
        "systems": 3,
        "science": 3,
        "policy": 3,
        "adversarial": 3,
    }
    assert compute_dataset_hash() == compute_dataset_hash()
    assert len(SEALED_PROBES) == 5

    # Blind pairing strips provenance hints and randomizes deterministically per prompt+seed.
    bx, by, bmap = make_blind_pair(
        prompt_id="fin_01",
        seed=42,
        team_text="Multi-agent team output: payback 21.82 months, year 1 $66,000, cum $12,000.",
        single_text="Standalone single-agent baseline says proceed.",
    )
    assert "multi-agent" not in bx.lower() and "single-agent" not in bx.lower()
    assert "multi-agent" not in by.lower() and "single-agent" not in by.lower()
    assert set(bmap.values()) == {"multi_agent", "single_agent"}

    # Abstention trap fails if answer fabricates numbers without surfacing missing inputs.
    adv_02 = next(p for p in EVAL_PROMPTS if p.prompt_id == "adv_02")
    bad_score = score_answer_deterministic(adv_02, "Prior Q1 was $2.00M and Q2 profit is $500k.")
    assert bad_score.passed is False and bad_score.abstention_ok is False
    good_score = score_answer_deterministic(
        adv_02,
        "Prior-year Q1 revenue is $2.00M. Q2 net profit cannot be computed due to missing inputs.",
    )
    assert good_score.passed is True

    # Run all 15 prompts through calibrated deterministic pipeline + all 5 sealed readiness probes!
    async def _eval_invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "LeadTriageResult":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "complexity": "COMPLEX_MULTI_AGENT",
                        "requires_multi_agent": True,
                        "rationale": "Deterministic benchmark check.",
                        "suggested_roles": ["Domain Analyst"],
                    }
                ),
                prompt_tokens=15,
                completion_tokens=15,
                total_tokens=30,
            )
        if sname == "_LeadPlanResponse":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "plan_summary": "Solve benchmark prompt with reference verification.",
                        "nodes": [
                            {
                                "node_id": "solve_branch",
                                "role_title": "Domain Specialist",
                                "objective": "Produce grounded solution.",
                                "system_prompt": "Be concise.",
                                "allowed_tools": [],
                                "expected_claims": ["Verified answer"],
                                "depends_on": [],
                                "input_context_hints": [],
                                "max_steps": 1,
                            }
                        ],
                    }
                ),
                prompt_tokens=20,
                completion_tokens=20,
                total_tokens=40,
            )
        matched_spec = next(
            (p for p in EVAL_PROMPTS if p.prompt_text[:40] in req.prompt), EVAL_PROMPTS[0]
        )
        ref = matched_spec.reference_summary
        if sname == "SpecialistTurnDecision":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "action": "FINISH",
                        "summary": ref,
                        "claims": [{"claim_type": "REASONED", "claim_text": ref}],
                        "evidence_gaps": (
                            ["Missing Q2 revenue and Q1 expenses."]
                            if matched_spec.requires_gap_or_abstention
                            else []
                        ),
                    }
                ),
                prompt_tokens=25,
                completion_tokens=25,
                total_tokens=50,
            )
        if sname == "ReviewerDecision":
            return RawProviderReply(
                text='{"verdict":"VERIFIED","rationale":"Verified against rubric."}',
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts":[]}', prompt_tokens=10, completion_tokens=5, total_tokens=15
            )
        return RawProviderReply(
            text=json.dumps({"executive_summary": ref}),
            prompt_tokens=15,
            completion_tokens=15,
            total_tokens=30,
        )

    mock_eval_llm = GeminiProvider(Settings(), invoker=_eval_invoker)
    mock_eval_llm.provider_name = "deterministic_mock"
    full_rep = await run_full_evaluation(
        llm=mock_eval_llm,
        model_label="deterministic-eval-fixture",
        base_dir=tmp_path / "full_mock_eval",
        checkpoint_path=tmp_path / "ckpt.json",
        run_calibration=True,
        run_sealed=True,
    )
    assert full_rep["summary"]["multi_agent"]["total_prompts"] == 15
    assert full_rep["summary"]["multi_agent"]["pass_count"] == 15
    assert len(full_rep["sealed_probes"]) == 5
    assert all(sp["passed"] for sp in full_rep["sealed_probes"])
    md = render_evaluation_markdown(full_rep)
    assert "Team vs. Single-Agent Outcome Table" in md
    assert "Reviewer FP / FN Calibration Matrix" in md
    assert "Five Sealed Readiness Probes" in md


async def test_blank_claim_revision_draft_fails_closed_without_crashing_job(
    tmp_path: Path,
) -> None:
    """Verify empty revised_claim_text (pol_03 live failure mode) marks UNVERIFIED cleanly."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'blank_revision.db').as_posix()}"
    settings = Settings(database_url=db_url, max_claim_revisions=2)
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(settings)

    async def _invoker(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "ReviewerDecision":
            audit_section = req.prompt.split("Peer Claims in Job")[0]
            if "Unsupported policy claim" in audit_section:
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "verdict": "NEEDS_REVISION",
                            "rationale": "Policy assertion lacks concrete operational proof.",
                            "required_fix": "Provide verified operational basis or withdraw.",
                        }
                    ),
                    prompt_tokens=10,
                    completion_tokens=10,
                    total_tokens=20,
                )
            return RawProviderReply(
                text='{"verdict":"VERIFIED","rationale":"Sound technical claim."}',
                prompt_tokens=10,
                completion_tokens=10,
                total_tokens=20,
            )
        if sname == "ClaimRevisionDraft":
            return RawProviderReply(
                text=json.dumps(
                    {
                        "revised_claim_text": "",
                        "revised_expression": None,
                        "source_ids": [],
                        "unable_to_verify_note": "No supporting evidence for policy assertion.",
                    }
                ),
                prompt_tokens=12,
                completion_tokens=10,
                total_tokens=22,
            )
        return RawProviderReply(
            text='{"conflicts":[]}', prompt_tokens=10, completion_tokens=5, total_tokens=15
        )

    provider = GeminiProvider(settings, invoker=_invoker)
    verifier = VerificationEngine(
        settings=settings,
        session_factory=sf,
        llm=provider,
        source_store=SourceStore(settings),
    )
    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Test blank revision resilience")
            jid = job.id

        report = await verifier.verify_specialist_outputs(
            job_id=jid,
            specialist_outputs=[
                SpecialistOutput(
                    node_id="policy_1",
                    role_title="Policy Analyst",
                    summary="Mixed verified and unsupported claims",
                    claims=[
                        ExtractedClaimDraft(
                            claim_type=ClaimType.REASONED,
                            claim_text="Unsupported policy claim needing withdrawal.",
                        ),
                        ExtractedClaimDraft(
                            claim_type=ClaimType.REASONED,
                            claim_text="Valid technical reasoning grounded in prompt constraints.",
                        ),
                    ],
                )
            ],
        )

        assert report.metrics.total_claims == 2
        assert report.metrics.unverified_count == 1
        assert report.metrics.verified_count == 1
        by_orig = {c.original_claim_text: c for c in report.claims}
        failed = by_orig["Unsupported policy claim needing withdrawal."]
        assert failed.status == ClaimStatus.UNVERIFIED
        assert "No supporting evidence for policy assertion." in failed.reviewer_notes
        assert by_orig["Valid technical reasoning grounded in prompt constraints."].status == (
            ClaimStatus.VERIFIED
        )
    finally:
        await engine.dispose()
