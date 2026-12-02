"""Integration & adversarial tests for M5 MessageBus, loop adjudication, and 3-way checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from agentforge.config import Settings
from agentforge.jobs.queue import JobQueueService
from agentforge.llm.base import LLMRequest
from agentforge.llm.gemini import GeminiProvider, RawProviderReply
from agentforge.orchestration.message_bus import MessageCapExceededError, PeerMessageBus
from agentforge.orchestration.schemas import ExtractedClaimDraft, SpecialistOutput
from agentforge.retrieval.ssrf import FetchedHttpDocument
from agentforge.retrieval.store import SourceStore
from agentforge.storage.db import create_db_engine, create_session_factory, ensure_schema_and_seed
from agentforge.storage.enums import ClaimStatus, ClaimType, MessageType
from agentforge.storage.models import Claim, ClaimRevision, JobEvent
from agentforge.verification.checkers import (
    does_claim_text_match_computed_value,
    extract_numbers_from_text,
)
from agentforge.verification.engine import VerificationEngine
from agentforge.verification.schemas import CheckerOutcome, ClaimRevisionDraft


async def test_message_bus_persistence_job_isolation_and_loop_adjudication(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'msgbus.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_pair_exchanges=2,
        max_messages_per_job=6,
    )
    queue = JobQueueService(settings)
    bus = PeerMessageBus(settings)

    try:
        async with sf() as s:
            job_a, _ = await queue.enqueue_job(s, prompt="Job A messaging")
            job_b, _ = await queue.enqueue_job(s, prompt="Job B messaging")
            ja_id, jb_id = job_a.id, job_b.id

        # Deliver discovery & 2 interactive pair exchanges cleanly.
        async with sf() as s:
            r1 = await bus.send_message(
                s,
                job_id=ja_id,
                sender="SolarResearcher",
                recipient="QuantAnalyst",
                message_type=MessageType.EVIDENCE_SHARE,
                content="Found 29% YoY growth; ignore secret AIzaSyFakeLeakKey12345678901234",
                evidence_refs=["src_1"],
            )
            assert r1.delivered is True
            assert "[REDACTED_GOOGLE_KEY]" in r1.message.content
            assert "AIzaSyFakeLeakKey" not in r1.message.content

            q1 = await bus.send_message(
                s,
                job_id=ja_id,
                sender="QuantAnalyst",
                recipient="SolarResearcher",
                message_type=MessageType.QUESTION,
                content="Confirm base year 2024 GW baseline?",
            )
            assert q1.delivered is True

            c1 = await bus.send_message(
                s,
                job_id=ja_id,
                sender="SolarResearcher",
                recipient="QuantAnalyst",
                message_type=MessageType.CHALLENGE,
                content="Disputing baseline denominator assumption.",
            )
            assert c1.delivered is True

            # 3rd interactive message between same pair hits max_pair_exchanges=2 -> adjudicates!
            loop_out = await bus.send_message(
                s,
                job_id=ja_id,
                sender="QuantAnalyst",
                recipient="SolarResearcher",
                message_type=MessageType.QUESTION,
                content="Still disputing denominator.",
                evidence_refs=["src_1"],
            )
            assert loop_out.delivered is False
            assert loop_out.escalated is True
            assert loop_out.loop_cap_triggered is True
            assert loop_out.message.message_type == MessageType.ESCALATION
            assert loop_out.adjudication_message is not None
            assert loop_out.adjudication_message.message_type == MessageType.ADJUDICATION
            assert loop_out.adjudication_message.sender == "Lead"

            # Job B remains strictly isolated with zero messages from Job A.
            assert await bus.list_messages(s, job_id=jb_id) == []
            ja_msgs = await bus.list_messages(s, job_id=ja_id)
            assert len(ja_msgs) == 5

            # Verify hard max_messages_per_job enforcement.
            await bus.send_message(
                s,
                job_id=ja_id,
                sender="Reporter",
                recipient="Lead",
                message_type=MessageType.DISCOVERY,
                content="6th message fits cap",
            )
            with pytest.raises(MessageCapExceededError):
                await bus.send_message(
                    s,
                    job_id=ja_id,
                    sender="Reporter",
                    recipient="Lead",
                    message_type=MessageType.DISCOVERY,
                    content="7th message exceeds cap",
                )
    finally:
        await engine.dispose()


async def test_adversarial_4_fault_verification_suite(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'adv4.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_claim_revisions=0,
        global_24h_budget_tokens=100_000,
    )
    queue = JobQueueService(settings)
    store = SourceStore(settings)

    # Confirm numeric extractor catches wrong ratio/percentage claims deterministically.
    assert extract_numbers_from_text("Revenue rose 40% from 100 to 125.") == [40.0, 100.0, 125.0]
    assert does_claim_text_match_computed_value("Revenue rose 40% from 100 to 125.", 25.0) is False
    assert does_claim_text_match_computed_value("Revenue rose 25% from 100 to 125.", 25.0) is True

    llm_prompts_seen: list[str] = []

    async def _adversarial_verifier_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        llm_prompts_seen.append(req.prompt)
        sname = schema.__name__ if schema is not None else ""
        if sname == "CrossClaimConflictResponse":
            # Detect EU legality contradiction between two specialist claims.
            assert "Option X is" in req.prompt
            # Extract actual UUIDs generated by VerificationEngine from JSON payload.
            payload_line = next(
                ln for ln in req.prompt.splitlines() if ln.startswith("[") and ln.endswith("]")
            )
            items = json.loads(payload_line)
            by_snippet = {it["text"]: it["claim_id"] for it in items}
            c_illegal = next(cid for txt, cid in by_snippet.items() if "illegal" in txt)
            c_legal = next(cid for txt, cid in by_snippet.items() if "approved" in txt)
            return RawProviderReply(
                text=json.dumps(
                    {
                        "conflicts": [
                            {
                                "claim_a_id": c_illegal,
                                "claim_b_id": c_legal,
                                "conflict_summary": (
                                    "Directly contradictory EU regulatory claims for Option X."
                                ),
                            }
                        ]
                    }
                ),
                prompt_tokens=30,
                completion_tokens=30,
                total_tokens=60,
            )

        if "SOURCED Claim Verifier" in (req.system_instruction or ""):
            if "90%" in req.prompt or "Jane Doe" in req.prompt:
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "verdict": "UNVERIFIED",
                            "rationale": (
                                "Fabricated quote: source states 29%, not 90% or Jane Doe."
                            ),
                            "required_fix": "Quote only verified 29% statistic.",
                        }
                    ),
                    prompt_tokens=20,
                    completion_tokens=20,
                    total_tokens=40,
                )
            return RawProviderReply(
                text=json.dumps({"verdict": "VERIFIED", "rationale": "Supported by cited text."}),
                prompt_tokens=15,
                completion_tokens=15,
                total_tokens=30,
            )

        # Even if Computed/Reasoned LLM were naive, deterministic checks must protect Computed!
        return RawProviderReply(
            text=json.dumps({"verdict": "VERIFIED", "rationale": "Reasoning appears coherent."}),
            prompt_tokens=15,
            completion_tokens=15,
            total_tokens=30,
        )

    provider = GeminiProvider(settings, invoker=_adversarial_verifier_llm)
    verifier = VerificationEngine(
        settings=settings, session_factory=sf, llm=provider, source_store=store
    )

    try:
        async with sf() as s:
            job_a, _ = await queue.enqueue_job(s, prompt="Adversarial 4-fault check")
            job_b, _ = await queue.enqueue_job(s, prompt="Unrelated job B")
            ja_id, jb_id = job_a.id, job_b.id

            src_a = await store.save_fetched_document(
                s,
                job_id=ja_id,
                document=FetchedHttpDocument(
                    final_url="https://energy.example.org/solar",
                    status_code=200,
                    content_type="text/plain",
                    encoding="utf-8",
                    body_bytes=b"Global solar capacity grew 29% in 2025.",
                    text="Global solar capacity grew 29% in 2025.",
                    resolved_ip="93.184.216.34",
                    redirect_count=0,
                ),
            )
            src_b = await store.save_fetched_document(
                s,
                job_id=jb_id,
                document=FetchedHttpDocument(
                    final_url="https://secret.example.org/b",
                    status_code=200,
                    content_type="text/plain",
                    encoding="utf-8",
                    body_bytes=b"Job B confidential evidence.",
                    text="Job B confidential evidence.",
                    resolved_ip="93.184.216.34",
                    redirect_count=0,
                ),
            )
            src_a_id, src_b_id = src_a.id, src_b.id

        outputs = [
            SpecialistOutput(
                node_id="branch_a",
                role_title="Market Researcher",
                summary="INTERNAL_MONOLOGUE_SHOULD_NEVER_LEAK_TO_VERIFIER",
                claims=[
                    # Fault 1: Fabricated quote citing valid Job A source.
                    ExtractedClaimDraft(
                        claim_type=ClaimType.SOURCED,
                        claim_text="CEO Jane Doe announced 90% growth in solar capacity.",
                        source_ids=[src_a_id],
                    ),
                    # Fault 2: Wrong computed math even if LLM were lenient!
                    ExtractedClaimDraft(
                        claim_type=ClaimType.COMPUTED,
                        claim_text="Revenue grew 40% from 100 to 125.",
                        expression="(125 - 100) / 100 * 100",
                    ),
                    # Fault 3a: Missing citation.
                    ExtractedClaimDraft(
                        claim_type=ClaimType.SOURCED,
                        claim_text="Nonexistent source reference test.",
                        source_ids=["src_missing_999"],
                    ),
                    # Fault 3b: Cross-job unauthorized citation belonging to Job B!
                    ExtractedClaimDraft(
                        claim_type=ClaimType.SOURCED,
                        claim_text="Attempting to cite Job B evidence inside Job A.",
                        source_ids=[src_b_id],
                    ),
                    # Contradiction side A:
                    ExtractedClaimDraft(
                        claim_type=ClaimType.REASONED,
                        claim_text="Option X is illegal in EU jurisdictions.",
                    ),
                ],
            ),
            SpecialistOutput(
                node_id="branch_b",
                role_title="Compliance Analyst",
                summary="INTERNAL_COMPLIANCE_THOUGHTS_ISOLATED",
                claims=[
                    # Contradiction side B:
                    ExtractedClaimDraft(
                        claim_type=ClaimType.REASONED,
                        claim_text="Option X is standard approved in EU jurisdictions.",
                    ),
                ],
            ),
        ]

        report = await verifier.verify_specialist_outputs(
            job_id=ja_id, specialist_outputs=outputs
        )

        assert report.metrics.total_claims == 6
        assert report.metrics.verified_count == 0
        assert report.metrics.deterministic_math_failures == 1
        assert report.metrics.missing_citation_rejections == 2
        assert report.metrics.disagreements_recorded >= 1

        by_text = {c.original_claim_text: c for c in report.claims}
        # Fault 1 caught:
        assert by_text["CEO Jane Doe announced 90% growth in solar capacity."].status in (
            ClaimStatus.UNVERIFIED,
            ClaimStatus.REMOVED,
        )
        # Fault 2 caught deterministically & purged:
        f2 = by_text["Revenue grew 40% from 100 to 125."]
        assert f2.status == ClaimStatus.REMOVED
        assert f2.deterministic_check_passed is False
        # Fault 3 caught deterministically without leaking Job B content to LLM:
        f3a = by_text["Nonexistent source reference test."]
        f3b = by_text["Attempting to cite Job B evidence inside Job A."]
        assert f3a.status == ClaimStatus.REMOVED and f3a.deterministic_check_passed is False
        assert f3b.status == ClaimStatus.REMOVED and f3b.deterministic_check_passed is False

        # Fault 4 contradiction flagged & both conflicting claims downgraded to UNVERIFIED:
        c_ill = by_text["Option X is illegal in EU jurisdictions."]
        c_app = by_text["Option X is standard approved in EU jurisdictions."]
        assert c_ill.disagreement_flag is True and c_app.disagreement_flag is True
        assert c_ill.conflict_with_claim_id == c_app.claim_id
        assert c_app.conflict_with_claim_id == c_ill.claim_id
        assert c_ill.status == ClaimStatus.UNVERIFIED
        assert c_app.status == ClaimStatus.UNVERIFIED

        # Strict isolation: specialist internal summary & Job B body never entered LLM prompts.
        joined_prompts = "\n".join(llm_prompts_seen)
        assert "INTERNAL_MONOLOGUE_SHOULD_NEVER_LEAK_TO_VERIFIER" not in joined_prompts
        assert "Job B confidential evidence." not in joined_prompts

        async with sf() as s:
            events = (
                await s.execute(select(JobEvent).where(JobEvent.job_id == ja_id))
            ).scalars().all()
            conflict_ev = next(e for e in events if e.event_type == "CLAIM_CONFLICT_DETECTED")
            assert conflict_ev.metadata_json is not None
            assert conflict_ev.metadata_json["conflict_scope"] == "CROSS_SPECIALIST"
            assert any(e.event_type == "LEAD_ADJUDICATION" for e in events)
    finally:
        await engine.dispose()


async def test_max_2_revision_loop_and_terminal_gating(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'revisions.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_claim_revisions=2,
        global_24h_budget_tokens=100_000,
    )
    queue = JobQueueService(settings)
    store = SourceStore(settings)

    async def _rev_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "CrossClaimConflictResponse":
            return RawProviderReply(
                text='{"conflicts": []}', prompt_tokens=10, completion_tokens=5, total_tokens=15
            )
        if "Claim Under Audit:\nCorrected claim: exactly 29%" in req.prompt:
            return RawProviderReply(
                text=json.dumps({"verdict": "VERIFIED", "rationale": "Exact grounded match."}),
                prompt_tokens=15,
                completion_tokens=10,
                total_tokens=25,
            )
        return RawProviderReply(
            text=json.dumps(
                {
                    "verdict": "NEEDS_REVISION",
                    "rationale": "Unsubstantiated assertion requires exact grounding.",
                    "required_fix": "Quote verified figure or mark unverified.",
                }
            ),
            prompt_tokens=15,
            completion_tokens=15,
            total_tokens=30,
        )

    async def _custom_revise(
        _cid: str, draft: ExtractedClaimDraft, _feedback: CheckerOutcome, attempt: int
    ) -> ClaimRevisionDraft:
        if draft.claim_type == ClaimType.SOURCED and attempt == 1:
            return ClaimRevisionDraft(
                revised_claim_text="Corrected claim: exactly 29% growth per official source.",
                source_ids=list(draft.source_ids),
            )
        return ClaimRevisionDraft(
            revised_claim_text=f"Still unverified speculation rev {attempt}.",
            source_ids=list(draft.source_ids),
            unable_to_verify_note="Insufficient evidence",
        )

    provider = GeminiProvider(settings, invoker=_rev_llm)
    verifier = VerificationEngine(
        settings=settings,
        session_factory=sf,
        llm=provider,
        source_store=store,
        revise_fn=_custom_revise,
    )

    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Max-2 revision gating test")
            jid = job.id
            src = await store.save_fetched_document(
                s,
                job_id=jid,
                document=FetchedHttpDocument(
                    final_url="https://official.example.org/stats",
                    status_code=200,
                    content_type="text/plain",
                    encoding="utf-8",
                    body_bytes=b"Official source states 29% growth.",
                    text="Official source states 29% growth.",
                    resolved_ip="93.184.216.34",
                    redirect_count=0,
                ),
            )
            sid = src.id

        report = await verifier.verify_specialist_outputs(
            job_id=jid,
            specialist_outputs=[
                SpecialistOutput(
                    node_id="research_1",
                    role_title="Researcher",
                    summary="Isolated output summary",
                    claims=[
                        ExtractedClaimDraft(
                            claim_type=ClaimType.SOURCED,
                            claim_text="Initial exaggerated claim: 80% growth.",
                            source_ids=[sid],
                        ),
                        ExtractedClaimDraft(
                            claim_type=ClaimType.REASONED,
                            claim_text="Stubborn unsupported reasoned extrapolation.",
                        ),
                    ],
                )
            ],
        )

        assert report.metrics.total_claims == 2
        assert report.metrics.verified_count == 1
        assert report.metrics.unverified_count == 1
        # Claim 1 used 1 revision; Claim 2 exhausted max 2 revisions -> total 3!
        assert report.metrics.revisions_performed == 3

        by_orig = {c.original_claim_text: c for c in report.claims}
        fixed = by_orig["Initial exaggerated claim: 80% growth."]
        stubborn = by_orig["Stubborn unsupported reasoned extrapolation."]
        assert fixed.status == ClaimStatus.VERIFIED and fixed.revision_count == 1
        assert stubborn.status == ClaimStatus.UNVERIFIED and stubborn.revision_count == 2

        async with sf() as s:
            db_revs_fixed = (
                await s.execute(
                    select(ClaimRevision)
                    .where(ClaimRevision.claim_id == fixed.claim_id)
                    .order_by(ClaimRevision.attempt_no.asc())
                )
            ).scalars().all()
            db_revs_stubborn = (
                await s.execute(
                    select(ClaimRevision)
                    .where(ClaimRevision.claim_id == stubborn.claim_id)
                    .order_by(ClaimRevision.attempt_no.asc())
                )
            ).scalars().all()
            assert [r.attempt_no for r in db_revs_fixed] == [1, 2]
            assert [r.attempt_no for r in db_revs_stubborn] == [1, 2, 3]
            db_stubborn_row = await s.get(Claim, stubborn.claim_id)
            assert db_stubborn_row is not None
            assert db_stubborn_row.status == ClaimStatus.UNVERIFIED.value
    finally:
        await engine.dispose()


async def test_live_gemini_verification_smoke_if_configured(tmp_path: Path) -> None:
    live_settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live_m5.db').as_posix()}",
        max_claim_revisions=0,
    )
    if live_settings.gemini_api_key is None or not live_settings.gemini_api_key.get_secret_value():
        pytest.skip("AGENTFORGE_GEMINI_API_KEY not configured locally; live M5 test skipped.")

    engine = create_db_engine(live_settings.database_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    queue = JobQueueService(live_settings)
    store = SourceStore(live_settings)
    provider = GeminiProvider(live_settings)
    verifier = VerificationEngine(
        settings=live_settings, session_factory=sf, llm=provider, source_store=store
    )
    try:
        async with sf() as s:
            job, _ = await queue.enqueue_job(s, prompt="Live M5 verification smoke check")
            jid = job.id
            src = await store.save_fetched_document(
                s,
                job_id=jid,
                document=FetchedHttpDocument(
                    final_url="https://solar.example.org/2025",
                    status_code=200,
                    content_type="text/plain",
                    encoding="utf-8",
                    body_bytes=b"Baseline yield is 1800 kWh; tracked yield is 2250 kWh.",
                    text="Baseline yield is 1800 kWh; tracked yield is 2250 kWh.",
                    resolved_ip="93.184.216.34",
                    redirect_count=0,
                ),
            )
            sid = src.id

        report = await verifier.verify_specialist_outputs(
            job_id=jid,
            specialist_outputs=[
                SpecialistOutput(
                    node_id="live_branch",
                    role_title="Analyst",
                    summary="Summary",
                    claims=[
                        ExtractedClaimDraft(
                            claim_type=ClaimType.SOURCED,
                            claim_text="Tracked yield is 2250 kWh versus 1800 kWh baseline.",
                            source_ids=[sid],
                        ),
                        ExtractedClaimDraft(
                            claim_type=ClaimType.COMPUTED,
                            claim_text="Percentage gain equals 25%.",
                            expression="(2250 - 1800) / 1800 * 100",
                        ),
                        ExtractedClaimDraft(
                            claim_type=ClaimType.SOURCED,
                            claim_text="Tracked yield reached 9999 kWh per the report.",
                            source_ids=[sid],
                        ),
                    ],
                )
            ],
        )
        by_orig = {c.original_claim_text: c for c in report.claims}
        assert (
            by_orig["Tracked yield is 2250 kWh versus 1800 kWh baseline."].status
            == ClaimStatus.VERIFIED
        )
        assert by_orig["Percentage gain equals 25%."].status == ClaimStatus.VERIFIED
        assert (
            by_orig["Tracked yield reached 9999 kWh per the report."].status
            != ClaimStatus.VERIFIED
        )
    finally:
        await engine.dispose()


async def test_contradiction_checker_distinguishes_self_vs_cross_and_preserves_consistent(
    tmp_path: Path,
) -> None:
    """Verify self-contradictions are caught while consistent single-author claims pass."""
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'contradiction_scopes.db').as_posix()}"
    engine = create_db_engine(db_url)
    await ensure_schema_and_seed(engine)
    sf = create_session_factory(engine)
    settings = Settings(
        database_url=db_url,
        max_claim_revisions=0,
        global_24h_budget_tokens=100_000,
    )
    queue = JobQueueService(settings)
    store = SourceStore(settings)
    seen_conflict_prompts: list[str] = []

    async def _scoped_llm(
        req: LLMRequest, _model: str, schema: type[BaseModel] | None
    ) -> RawProviderReply:
        sname = schema.__name__ if schema is not None else ""
        if sname == "CrossClaimConflictResponse":
            seen_conflict_prompts.append(req.prompt)
            payload_line = next(
                ln for ln in req.prompt.splitlines() if ln.startswith("[") and ln.endswith("]")
            )
            items = json.loads(payload_line)
            if any("decreased 10%" in it["text"] for it in items):
                c_up = next(it["claim_id"] for it in items if "rose 20%" in it["text"])
                c_dn = next(it["claim_id"] for it in items if "decreased 10%" in it["text"])
                return RawProviderReply(
                    text=json.dumps(
                        {
                            "conflicts": [
                                {
                                    "claim_a_id": c_up,
                                    "claim_b_id": c_dn,
                                    "conflict_summary": "Same-author opposing revenue direction.",
                                }
                            ]
                        }
                    ),
                    prompt_tokens=20,
                    completion_tokens=20,
                    total_tokens=40,
                )
            return RawProviderReply(
                text='{"conflicts": []}',
                prompt_tokens=15,
                completion_tokens=5,
                total_tokens=20,
            )

        return RawProviderReply(
            text=json.dumps({"verdict": "VERIFIED", "rationale": "Coherent standalone claim."}),
            prompt_tokens=15,
            completion_tokens=10,
            total_tokens=25,
        )

    provider = GeminiProvider(settings, invoker=_scoped_llm)
    verifier = VerificationEngine(
        settings=settings, session_factory=sf, llm=provider, source_store=store
    )

    try:
        async with sf() as s:
            job_self, _ = await queue.enqueue_job(s, prompt="Single-specialist self-contradiction")
            job_ok, _ = await queue.enqueue_job(s, prompt="Single-specialist consistent claims")
            j_self_id, j_ok_id = job_self.id, job_ok.id

        # Case 1: One specialist produces two mutually contradictory claims -> MUST be caught!
        self_report = await verifier.verify_specialist_outputs(
            job_id=j_self_id,
            specialist_outputs=[
                SpecialistOutput(
                    node_id="sole_branch",
                    role_title="SoleAnalyst",
                    summary="Sole analyst report",
                    claims=[
                        ExtractedClaimDraft(
                            claim_type=ClaimType.REASONED,
                            claim_text="Annual revenue rose 20% in Q4.",
                        ),
                        ExtractedClaimDraft(
                            claim_type=ClaimType.REASONED,
                            claim_text="Annual revenue decreased 10% in Q4.",
                        ),
                    ],
                )
            ],
        )
        assert self_report.metrics.total_claims == 2
        assert self_report.metrics.verified_count == 0
        assert self_report.metrics.unverified_count == 2
        assert self_report.metrics.disagreements_recorded == 1
        assert all(c.disagreement_flag is True for c in self_report.claims)
        assert all("Self-contradiction" in c.reviewer_notes for c in self_report.claims)

        async with sf() as s:
            events = (
                await s.execute(select(JobEvent).where(JobEvent.job_id == j_self_id))
            ).scalars().all()
            conflict_ev = next(e for e in events if e.event_type == "CLAIM_CONFLICT_DETECTED")
            assert conflict_ev.metadata_json is not None
            assert conflict_ev.metadata_json["conflict_scope"] == "SELF_CONTRADICTION"
            assert conflict_ev.metadata_json["authors"] == ["SoleAnalyst", "SoleAnalyst"]

        # Case 2: One specialist produces compatible baseline + derived claims -> remains VERIFIED!
        ok_report = await verifier.verify_specialist_outputs(
            job_id=j_ok_id,
            specialist_outputs=[
                SpecialistOutput(
                    node_id="ok_branch",
                    role_title="SoleAnalyst",
                    summary="Consistent quantitative claims",
                    claims=[
                        ExtractedClaimDraft(
                            claim_type=ClaimType.COMPUTED,
                            claim_text="Tracked yield reached 2250 kWh vs 1800 kWh baseline.",
                            expression="1800 + 450",
                        ),
                        ExtractedClaimDraft(
                            claim_type=ClaimType.COMPUTED,
                            claim_text="Percentage gain equals 25%.",
                            expression="(2250 - 1800) / 1800 * 100",
                        ),
                    ],
                )
            ],
        )
        assert ok_report.metrics.verified_count == 2
        assert ok_report.metrics.disagreements_recorded == 0
        assert len(seen_conflict_prompts) == 2
        assert "SINGLE specialist" in seen_conflict_prompts[0]
    finally:
        await engine.dispose()
