"""VerificationEngine: isolated 3-way claim auditing, max-2 revisions, and strict gating."""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import Settings, redact_secrets
from agentforge.llm.base import LLMProvider, LLMRequest
from agentforge.orchestration.message_bus import PeerMessageBus
from agentforge.orchestration.schemas import (
    ExtractedClaimDraft,
    SpecialistOutput,
    make_task_node_db_id,
)
from agentforge.retrieval.store import SourceStore
from agentforge.storage.db import begin_write_transaction
from agentforge.storage.enums import (
    ClaimStatus,
    ClaimType,
    MessageType,
    VerificationVerdict,
)
from agentforge.storage.models import Claim, ClaimRevision, JobEvent, TaskNode, utc_now
from agentforge.tools.math_eval import MathEvaluationError, evaluate_math_expression
from agentforge.verification.checkers import (
    ComputedChecker,
    ReasonedChecker,
    SourcedChecker,
)
from agentforge.verification.schemas import (
    CheckerOutcome,
    ClaimRevisionDraft,
    VerificationMetricsSnapshot,
    VerificationReport,
    VerifiedClaimRecord,
)

ClaimRevisionCallback = Callable[
    [str, ExtractedClaimDraft, CheckerOutcome, int],
    Awaitable[ClaimRevisionDraft],
]


def _generate_claim_id() -> str:
    return f"clm_{secrets.token_urlsafe(12)}"


def _generate_revision_id() -> str:
    return f"rev_{secrets.token_urlsafe(12)}"


def _resolve_terminal_status(last_outcome: CheckerOutcome) -> ClaimStatus:
    """Strictly determine post-revision failure gate: NEVER emits VERIFIED on failure."""
    if last_outcome.verdict == VerificationVerdict.VERIFIED:
        return ClaimStatus.VERIFIED
    if (
        last_outcome.verdict == VerificationVerdict.REMOVED
        or last_outcome.deterministic_check_passed is False
    ):
        return ClaimStatus.REMOVED
    return ClaimStatus.UNVERIFIED


class VerificationEngine:
    """Orchestrates isolated 3-way claim verification, max-2 revisions, and conflict gating."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        llm: LLMProvider,
        source_store: SourceStore | None = None,
        message_bus: PeerMessageBus | None = None,
        revise_fn: ClaimRevisionCallback | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._llm = llm
        self._source_store = source_store or SourceStore(settings)
        self._bus = message_bus or PeerMessageBus(settings, llm=llm)
        self._revise_fn = revise_fn
        self._sourced = SourcedChecker(
            settings=settings, llm=llm, source_store=self._source_store
        )
        self._computed = ComputedChecker(settings=settings, llm=llm)
        self._reasoned = ReasonedChecker(settings=settings, llm=llm)

    async def _default_revise_claim(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        task_id: str | None,
        draft: ExtractedClaimDraft,
        feedback: CheckerOutcome,
    ) -> ClaimRevisionDraft:
        was_clean = not session.in_transaction()
        framed_blocks: list[str] = []
        for sid in draft.source_ids:
            framed = await self._source_store.read_framed_source(
                session, job_id=job_id, source_id=sid
            )
            if framed is not None:
                framed_blocks.append(framed)
        if was_clean and session.in_transaction():
            await session.rollback()

        ast_hint = ""
        if draft.claim_type == ClaimType.COMPUTED and draft.expression:
            try:
                m_res = evaluate_math_expression(draft.expression, settings=self._settings)
                ast_hint = (
                    f"\nDeterministic AST result of `{draft.expression}`: "
                    f"{m_res.formatted_value}"
                )
            except MathEvaluationError:
                pass

        req = LLMRequest(
            prompt=(
                f"Original Claim ({draft.claim_type.value}): {draft.claim_text}\n"
                f"Verifier Rejection Reason: {feedback.reviewer_notes}\n"
                f"Required Fix: {feedback.required_fix}{ast_hint}\n\n"
                f"Allowed Evidence:\n{chr(10).join(framed_blocks) or 'None cited'}\n\n"
                "Revise the claim strictly using verified evidence/calculations ONLY, or leave "
                "revised_claim_text empty and set unable_to_verify_note non-empty if unsupported."
            ),
            system_instruction=(
                "You are revising a rejected claim to conform strictly to verified evidence. "
                "Do not invent facts or quotes."
            ),
            max_output_tokens=512,
            temperature=0.0,
        )
        try:
            res = await self._llm.complete_structured(
                session,
                job_id=job_id,
                task_id=task_id,
                request=req,
                response_schema=ClaimRevisionDraft,
            )
        except (ValidationError, json.JSONDecodeError) as exc:
            return ClaimRevisionDraft(
                revised_claim_text="",
                source_ids=[],
                unable_to_verify_note=f"Revision response failed validation: {exc}"[:400],
            )
        assert res.parsed is not None
        return res.parsed

    async def _run_single_check(
        self,
        *,
        job_id: str,
        task_id: str | None,
        draft: ExtractedClaimDraft,
        peer_claims: Sequence[tuple[str, str]],
    ) -> CheckerOutcome:
        async with self._session_factory() as session:
            if draft.claim_type == ClaimType.SOURCED:
                return await self._sourced.verify(
                    session, job_id=job_id, claim=draft, task_id=task_id
                )
            if draft.claim_type == ClaimType.COMPUTED:
                return await self._computed.verify(
                    session, job_id=job_id, claim=draft, task_id=task_id
                )
            return await self._reasoned.verify(
                session,
                job_id=job_id,
                claim=draft,
                peer_claims_context=peer_claims,
                task_id=task_id,
            )

    async def _persist_claim_row(
        self,
        *,
        claim_id: str,
        job_id: str,
        task_id: str | None,
        author_agent: str,
        draft: ExtractedClaimDraft,
    ) -> None:
        async with self._session_factory() as session, begin_write_transaction(session):
            session.add(
                Claim(
                    id=claim_id,
                    job_id=job_id,
                    task_id=task_id,
                    author_agent=author_agent,
                    claim_type=draft.claim_type.value,
                    claim_text=draft.claim_text,
                    status=ClaimStatus.PENDING.value,
                    support_payload_json={
                        "original_claim_text": draft.claim_text,
                        "source_ids": list(draft.source_ids),
                        "expression": draft.expression,
                    },
                    revision_count=0,
                    created_at=utc_now(),
                )
            )

    async def _persist_revision_and_status(
        self,
        *,
        claim_id: str,
        job_id: str,
        attempt_no: int,
        revision_count: int,
        original_claim_text: str,
        draft: ExtractedClaimDraft,
        outcome: CheckerOutcome,
        status: ClaimStatus,
    ) -> None:
        secrets_list = self._settings.active_secrets()
        safe_notes = redact_secrets(outcome.reviewer_notes, secrets_list)
        async with self._session_factory() as session, begin_write_transaction(session):
            session.add(
                ClaimRevision(
                    id=_generate_revision_id(),
                    job_id=job_id,
                    claim_id=claim_id,
                    attempt_no=attempt_no,
                    claim_text_snapshot=draft.claim_text,
                    verdict=outcome.verdict.value,
                    deterministic_check_passed=outcome.deterministic_check_passed,
                    reviewer_notes=safe_notes[:2000],
                    created_at=utc_now(),
                )
            )
            await session.execute(
                update(Claim)
                .where(Claim.id == claim_id)
                .values(
                    claim_text=draft.claim_text,
                    status=status.value,
                    revision_count=revision_count,
                    support_payload_json={
                        "original_claim_text": original_claim_text,
                        "source_ids": list(draft.source_ids),
                        "expression": draft.expression,
                        "disagreement_flag": outcome.disagreement_flag,
                        "conflict_with_claim_id": outcome.conflict_with_claim_id,
                    },
                )
            )

    async def verify_specialist_outputs(
        self,
        *,
        job_id: str,
        specialist_outputs: Sequence[SpecialistOutput],
    ) -> VerificationReport:
        """Audit specialist claims in fresh isolated contexts with bounded revisions."""
        async with self._session_factory() as lookup_sess:
            existing_task_node_ids = set(
                (
                    await lookup_sess.execute(
                        select(TaskNode.id).where(TaskNode.job_id == job_id)
                    )
                )
                .scalars()
                .all()
            )
            existing_claim_rows = (
                await lookup_sess.execute(
                    select(Claim)
                    .where(Claim.job_id == job_id)
                    .order_by(Claim.created_at.asc(), Claim.id.asc())
                )
            ).scalars().all()
            existing_rev_rows = (
                await lookup_sess.execute(
                    select(ClaimRevision)
                    .where(ClaimRevision.job_id == job_id)
                    .order_by(ClaimRevision.attempt_no.asc(), ClaimRevision.id.asc())
                )
            ).scalars().all()

        revs_by_claim: dict[str, list[ClaimRevision]] = {}
        for rev in existing_rev_rows:
            revs_by_claim.setdefault(rev.claim_id, []).append(rev)

        existing_by_key: dict[tuple[str, str, str, str], Claim] = {}
        for c_row in existing_claim_rows:
            payload = c_row.support_payload_json or {}
            c_revs = revs_by_claim.get(c_row.id, [])
            orig = str(
                payload.get("original_claim_text")
                or (c_revs[0].claim_text_snapshot if c_revs else c_row.claim_text)
            )
            existing_by_key[(c_row.task_id or "", c_row.author_agent, c_row.claim_type, orig)] = (
                c_row
            )

        queued_items: list[tuple[str, str | None, str, ExtractedClaimDraft]] = []
        for out in specialist_outputs:
            candidate_task_id = make_task_node_db_id(job_id, out.node_id)
            db_task_id = candidate_task_id if candidate_task_id in existing_task_node_ids else None
            for draft in out.claims:
                if len(queued_items) >= self._settings.max_claims_per_job:
                    break
                key = (db_task_id or "", out.role_title, draft.claim_type.value, draft.claim_text)
                matched = existing_by_key.get(key)
                cid = matched.id if matched is not None else _generate_claim_id()
                queued_items.append((cid, db_task_id, out.role_title, draft))

        metrics = VerificationMetricsSnapshot(total_claims=len(queued_items))
        verified_records: list[VerifiedClaimRecord] = []
        prior_clean_claims: list[tuple[str, str]] = []

        for claim_id, db_task_id, author_agent, initial_draft in queued_items:
            key = (
                db_task_id or "",
                author_agent,
                initial_draft.claim_type.value,
                initial_draft.claim_text,
            )
            existing_row = existing_by_key.get(key)
            if existing_row is not None and existing_row.status in (
                ClaimStatus.VERIFIED.value,
                ClaimStatus.UNVERIFIED.value,
                ClaimStatus.REMOVED.value,
            ):
                revs = revs_by_claim.get(existing_row.id, [])
                latest_rev = revs[-1] if revs else None
                first_rev = revs[0] if revs else None
                payload = existing_row.support_payload_json or {}
                det_flag = latest_rev.deterministic_check_passed if latest_rev else None
                if first_rev is not None and first_rev.deterministic_check_passed is False:
                    if initial_draft.claim_type == ClaimType.COMPUTED:
                        metrics.deterministic_math_failures += 1
                    elif initial_draft.claim_type == ClaimType.SOURCED:
                        metrics.missing_citation_rejections += 1
                metrics.revisions_performed += existing_row.revision_count
                disagree = bool(payload.get("disagreement_flag", False))
                if disagree:
                    metrics.disagreements_recorded += 1
                term_status = ClaimStatus(existing_row.status)
                rec = VerifiedClaimRecord(
                    claim_id=existing_row.id,
                    task_id=existing_row.task_id,
                    author_agent=existing_row.author_agent,
                    claim_type=ClaimType(existing_row.claim_type),
                    original_claim_text=initial_draft.claim_text,
                    final_claim_text=existing_row.claim_text,
                    status=term_status,
                    revision_count=existing_row.revision_count,
                    deterministic_check_passed=det_flag,
                    disagreement_flag=disagree,
                    conflict_with_claim_id=(
                        str(payload["conflict_with_claim_id"])
                        if payload.get("conflict_with_claim_id") is not None
                        else None
                    ),
                    reviewer_notes=(latest_rev.reviewer_notes or "") if latest_rev else "",
                    source_ids=list(payload.get("source_ids") or initial_draft.source_ids),
                    expression=payload.get("expression", initial_draft.expression),
                )
                verified_records.append(rec)
                if term_status != ClaimStatus.REMOVED:
                    prior_clean_claims.append((existing_row.id, existing_row.claim_text))
                continue

            current_draft = initial_draft
            if existing_row is None:
                await self._persist_claim_row(
                    claim_id=claim_id,
                    job_id=job_id,
                    task_id=db_task_id,
                    author_agent=author_agent,
                    draft=current_draft,
                )

            prior_revs = revs_by_claim.get(claim_id, [])
            attempt_offset = max((r.attempt_no for r in prior_revs), default=0)

            outcome = await self._run_single_check(
                job_id=job_id,
                task_id=db_task_id,
                draft=current_draft,
                peer_claims=prior_clean_claims,
            )
            if outcome.deterministic_check_passed is False:
                if current_draft.claim_type == ClaimType.COMPUTED:
                    metrics.deterministic_math_failures += 1
                elif current_draft.claim_type == ClaimType.SOURCED:
                    metrics.missing_citation_rejections += 1

            revisions_used = 0
            attempt_no = attempt_offset + 1
            if outcome.verdict == VerificationVerdict.VERIFIED:
                await self._persist_revision_and_status(
                    claim_id=claim_id,
                    job_id=job_id,
                    attempt_no=attempt_no,
                    revision_count=0,
                    original_claim_text=initial_draft.claim_text,
                    draft=current_draft,
                    outcome=outcome,
                    status=ClaimStatus.VERIFIED,
                )
                terminal_status = ClaimStatus.VERIFIED
            else:
                await self._persist_revision_and_status(
                    claim_id=claim_id,
                    job_id=job_id,
                    attempt_no=attempt_no,
                    revision_count=0,
                    original_claim_text=initial_draft.claim_text,
                    draft=current_draft,
                    outcome=outcome,
                    status=ClaimStatus.PENDING,
                )
                terminal_status = _resolve_terminal_status(outcome)

                for rev_idx in range(1, self._settings.max_claim_revisions + 1):
                    revisions_used = rev_idx
                    attempt_no = attempt_offset + 1 + rev_idx
                    metrics.revisions_performed += 1

                    # Record typed REVISION_REQUEST via job MessageBus cleanly.
                    try:
                        async with self._session_factory() as bus_sess:
                            await self._bus.send_message(
                                bus_sess,
                                job_id=job_id,
                                sender=f"Verifier_{current_draft.claim_type.value}",
                                recipient=author_agent,
                                message_type=MessageType.REVISION_REQUEST,
                                content=(
                                    f"Revision {rev_idx} requested for claim '{claim_id}': "
                                    f"{outcome.reviewer_notes[:300]}"
                                ),
                                evidence_refs=current_draft.source_ids,
                                task_id=db_task_id,
                                auto_adjudicate_on_loop=False,
                            )
                    except Exception:
                        pass

                    if self._revise_fn is not None:
                        rev_draft = await self._revise_fn(
                            claim_id, current_draft, outcome, rev_idx
                        )
                    else:
                        async with self._session_factory() as rev_sess:
                            rev_draft = await self._default_revise_claim(
                                rev_sess,
                                job_id=job_id,
                                task_id=db_task_id,
                                draft=current_draft,
                                feedback=outcome,
                            )

                    if len(rev_draft.revised_claim_text.strip()) < 3:
                        fail_verdict = (
                            VerificationVerdict.REMOVED
                            if (
                                outcome.verdict == VerificationVerdict.REMOVED
                                or outcome.deterministic_check_passed is False
                            )
                            else VerificationVerdict.UNVERIFIED
                        )
                        note_text = (
                            rev_draft.unable_to_verify_note.strip()
                            or outcome.reviewer_notes
                            or "Unable to revise claim against verified evidence."
                        )
                        outcome = CheckerOutcome(
                            verdict=fail_verdict,
                            deterministic_check_passed=outcome.deterministic_check_passed,
                            reviewer_notes=note_text[:1500],
                            required_fix=outcome.required_fix,
                            disagreement_flag=outcome.disagreement_flag,
                            conflict_with_claim_id=outcome.conflict_with_claim_id,
                        )
                        terminal_status = _resolve_terminal_status(outcome)
                        await self._persist_revision_and_status(
                            claim_id=claim_id,
                            job_id=job_id,
                            attempt_no=attempt_no,
                            revision_count=revisions_used,
                            original_claim_text=initial_draft.claim_text,
                            draft=current_draft,
                            outcome=outcome,
                            status=terminal_status,
                        )
                        break

                    current_draft = ExtractedClaimDraft(
                        claim_type=current_draft.claim_type,
                        claim_text=rev_draft.revised_claim_text,
                        source_ids=rev_draft.source_ids or current_draft.source_ids,
                        expression=rev_draft.revised_expression or current_draft.expression,
                        confidence_note=current_draft.confidence_note,
                    )

                    outcome = await self._run_single_check(
                        job_id=job_id,
                        task_id=db_task_id,
                        draft=current_draft,
                        peer_claims=prior_clean_claims,
                    )
                    if outcome.verdict == VerificationVerdict.VERIFIED:
                        terminal_status = ClaimStatus.VERIFIED
                        await self._persist_revision_and_status(
                            claim_id=claim_id,
                            job_id=job_id,
                            attempt_no=attempt_no,
                            revision_count=revisions_used,
                            original_claim_text=initial_draft.claim_text,
                            draft=current_draft,
                            outcome=outcome,
                            status=terminal_status,
                        )
                        break

                    if rev_idx == self._settings.max_claim_revisions:
                        terminal_status = _resolve_terminal_status(outcome)
                        await self._persist_revision_and_status(
                            claim_id=claim_id,
                            job_id=job_id,
                            attempt_no=attempt_no,
                            revision_count=revisions_used,
                            original_claim_text=initial_draft.claim_text,
                            draft=current_draft,
                            outcome=outcome,
                            status=terminal_status,
                        )
                    else:
                        await self._persist_revision_and_status(
                            claim_id=claim_id,
                            job_id=job_id,
                            attempt_no=attempt_no,
                            revision_count=revisions_used,
                            original_claim_text=initial_draft.claim_text,
                            draft=current_draft,
                            outcome=outcome,
                            status=ClaimStatus.PENDING,
                        )

                if self._settings.max_claim_revisions == 0:
                    terminal_status = _resolve_terminal_status(outcome)
                    await self._persist_revision_and_status(
                        claim_id=claim_id,
                        job_id=job_id,
                        attempt_no=attempt_no,
                        revision_count=0,
                        original_claim_text=initial_draft.claim_text,
                        draft=current_draft,
                        outcome=outcome,
                        status=terminal_status,
                    )

            if outcome.disagreement_flag:
                metrics.disagreements_recorded += 1

            record = VerifiedClaimRecord(
                claim_id=claim_id,
                task_id=db_task_id,
                author_agent=author_agent,
                claim_type=current_draft.claim_type,
                original_claim_text=initial_draft.claim_text,
                final_claim_text=current_draft.claim_text,
                status=terminal_status,
                revision_count=revisions_used,
                deterministic_check_passed=outcome.deterministic_check_passed,
                disagreement_flag=outcome.disagreement_flag,
                conflict_with_claim_id=outcome.conflict_with_claim_id,
                reviewer_notes=outcome.reviewer_notes,
                source_ids=list(current_draft.source_ids),
                expression=current_draft.expression,
            )
            verified_records.append(record)
            if terminal_status != ClaimStatus.REMOVED:
                prior_clean_claims.append((claim_id, current_draft.claim_text))

        # Cross-claim contradiction sweep across VERIFIED claims only (rejected/unverified
        # claims must never poison or downgrade independently verified facts).
        active_for_conflict = [
            (r.claim_id, r.author_agent, r.final_claim_text)
            for r in verified_records
            if r.status == ClaimStatus.VERIFIED
        ]
        if len(active_for_conflict) >= 2:
            async with self._session_factory() as conf_sess:
                conflicts = await self._reasoned.check_contradictions(
                    conf_sess, job_id=job_id, claim_pairs_input=active_for_conflict
                )
            by_id: dict[str, VerifiedClaimRecord] = {r.claim_id: r for r in verified_records}
            for conflict in conflicts:
                a_rec = by_id.get(conflict.claim_a_id)
                b_rec = by_id.get(conflict.claim_b_id)
                if a_rec is None or b_rec is None or a_rec.claim_id == b_rec.claim_id:
                    continue
                conflict_scope = (
                    "SELF_CONTRADICTION"
                    if a_rec.author_agent == b_rec.author_agent
                    else "CROSS_SPECIALIST"
                )
                conflict_label = (
                    "Self-contradiction"
                    if conflict_scope == "SELF_CONTRADICTION"
                    else "Cross-specialist contradiction"
                )
                metrics.disagreements_recorded += 1
                a_rec.disagreement_flag = True
                a_rec.conflict_with_claim_id = b_rec.claim_id
                b_rec.disagreement_flag = True
                b_rec.conflict_with_claim_id = a_rec.claim_id

                # Downgrade mutually contradicting claims to UNVERIFIED and escalate to Lead.
                async with self._session_factory() as upd_sess, begin_write_transaction(upd_sess):
                    for rec, peer_id in ((a_rec, b_rec.claim_id), (b_rec, a_rec.claim_id)):
                        if rec.status == ClaimStatus.VERIFIED:
                            rec.status = ClaimStatus.UNVERIFIED
                        rec.reviewer_notes = (
                            f"{rec.reviewer_notes} | {conflict_label} with {peer_id}: "
                            f"{conflict.conflict_summary}"
                        ).strip(" |")
                        conflict_payload: dict[str, Any] = {
                            "original_claim_text": rec.original_claim_text,
                            "source_ids": rec.source_ids,
                            "expression": rec.expression,
                            "disagreement_flag": True,
                            "conflict_with_claim_id": peer_id,
                            "conflict_scope": conflict_scope,
                            "conflict_summary": conflict.conflict_summary,
                        }
                        await upd_sess.execute(
                            update(Claim)
                            .where(Claim.id == rec.claim_id)
                            .values(
                                status=rec.status.value,
                                support_payload_json=conflict_payload,
                            )
                        )
                        upd_sess.add(
                            ClaimRevision(
                                id=_generate_revision_id(),
                                job_id=job_id,
                                claim_id=rec.claim_id,
                                attempt_no=rec.revision_count + 2,
                                claim_text_snapshot=rec.final_claim_text,
                                verdict=VerificationVerdict.UNVERIFIED.value,
                                deterministic_check_passed=rec.deterministic_check_passed,
                                reviewer_notes=(
                                    f"Downgraded due to {conflict_label.lower()} with {peer_id}: "
                                    f"{conflict.conflict_summary}"
                                )[:2000],
                                created_at=utc_now(),
                            )
                        )
                    upd_sess.add(
                        JobEvent(
                            job_id=job_id,
                            event_type="CLAIM_CONFLICT_DETECTED",
                            message=(
                                f"{conflict_label} between {a_rec.claim_id} and {b_rec.claim_id}"
                            ),
                            metadata_json={
                                "claim_a_id": a_rec.claim_id,
                                "claim_b_id": b_rec.claim_id,
                                "conflict_scope": conflict_scope,
                                "authors": [a_rec.author_agent, b_rec.author_agent],
                                "summary": conflict.conflict_summary[:300],
                            },
                            created_at=utc_now(),
                        )
                    )
                async with self._session_factory() as bus_sess:
                    await self._bus.adjudicate_dispute(
                        bus_sess,
                        job_id=job_id,
                        participant_a=a_rec.author_agent,
                        participant_b=b_rec.author_agent,
                        topic_summary=conflict.conflict_summary,
                        evidence_refs=[*a_rec.source_ids, *b_rec.source_ids],
                    )

        for r in verified_records:
            if r.status == ClaimStatus.VERIFIED:
                metrics.verified_count += 1
            elif r.status == ClaimStatus.UNVERIFIED:
                metrics.unverified_count += 1
            else:
                metrics.removed_count += 1

        return VerificationReport(job_id=job_id, claims=verified_records, metrics=metrics)
