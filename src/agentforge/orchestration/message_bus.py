"""Typed per-job peer MessageBus with pair loop caps and Lead dispute adjudication."""

from __future__ import annotations

import secrets
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentforge.config import Settings, redact_secrets
from agentforge.llm.base import LLMProvider, LLMRequest
from agentforge.storage.db import begin_write_transaction, get_dialect_name
from agentforge.storage.enums import MessageType
from agentforge.storage.models import AgentMessage, Job, JobEvent, utc_now

_INTERACTIVE_TYPES = frozenset(
    {
        MessageType.QUESTION.value,
        MessageType.CHALLENGE.value,
        MessageType.REVISION_REQUEST.value,
    }
)


class MessageCapExceededError(RuntimeError):
    """Raised when total messages in a single job reach `max_messages_per_job`."""


class PairLoopDetectedError(RuntimeError):
    """Raised when a peer exchange loop reaches `max_pair_exchanges` with auto_adjudicate off."""


class _LeadAdjudicationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_summary: str = Field(..., min_length=4, max_length=1500)
    winning_position: str = Field(..., min_length=2, max_length=300)


class AgentMessageEnvelope(BaseModel):
    """Typed message representation persisted in `agent_messages`."""

    model_config = ConfigDict(extra="forbid")

    message_id: str
    job_id: str
    task_id: str | None = None
    sender: str
    recipient: str
    message_type: MessageType
    content: str
    evidence_refs: list[str] = Field(default_factory=list)
    created_at: datetime


class SendMessageOutcome(BaseModel):
    """Outcome returned when routing a typed message over PeerMessageBus."""

    model_config = ConfigDict(extra="forbid")

    delivered: bool
    escalated: bool = False
    loop_cap_triggered: bool = False
    message: AgentMessageEnvelope
    adjudication_message: AgentMessageEnvelope | None = None


def _generate_message_id() -> str:
    return f"msg_{secrets.token_urlsafe(12)}"


def _to_envelope(row: AgentMessage) -> AgentMessageEnvelope:
    return AgentMessageEnvelope(
        message_id=row.id,
        job_id=row.job_id,
        task_id=row.task_id,
        sender=row.sender,
        recipient=row.recipient,
        message_type=MessageType(row.message_type),
        content=row.content,
        evidence_refs=list(row.evidence_refs_json or []),
        created_at=row.created_at,
    )


class PeerMessageBus:
    """Job-scoped typed message bus enforcing loop caps and Lead adjudication."""

    def __init__(
        self,
        settings: Settings,
        *,
        llm: LLMProvider | None = None,
    ) -> None:
        self._settings = settings
        self._llm = llm

    async def adjudicate_dispute(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        participant_a: str,
        participant_b: str,
        topic_summary: str,
        evidence_refs: list[str] | None = None,
        task_id: str | None = None,
    ) -> AgentMessageEnvelope:
        """Issue a binding Lead ADJUDICATION message ending an escalated dispute/loop."""
        secrets_list = self._settings.active_secrets()
        safe_topic = redact_secrets(topic_summary, secrets_list)
        refs = list(dict.fromkeys(evidence_refs or []))

        if self._llm is not None:
            try:
                req = LLMRequest(
                    prompt=(
                        f"Dispute between '{participant_a}' and '{participant_b}'.\n"
                        f"Evidence Refs: {refs or ['none']}\n"
                        f"Context:\n{safe_topic[:1500]}\n\n"
                        "Issue a concise, binding adjudication favoring verified evidence only."
                    ),
                    system_instruction=(
                        "You are the AgentForge Lead Adjudicator resolving a specialist loop. "
                        "Favor grounded evidence and reject unsupported assertions."
                    ),
                    max_output_tokens=512,
                    temperature=0.0,
                )
                res = await self._llm.complete_structured(
                    session,
                    job_id=job_id,
                    task_id=task_id,
                    request=req,
                    response_schema=_LeadAdjudicationOutput,
                )
                assert res.parsed is not None
                adj_text = (
                    f"[LEAD ADJUDICATION — {res.parsed.winning_position}] "
                    f"{res.parsed.decision_summary}"
                )
            except Exception as exc:
                safe_err = redact_secrets(str(exc), secrets_list)
                adj_text = (
                    f"[LEAD ADJUDICATION] Terminated loop between {participant_a} and "
                    f"{participant_b}; fallback rule prioritizes verified evidence only "
                    f"({safe_err[:120]})."
                )
        else:
            adj_text = (
                f"[LEAD ADJUDICATION] Terminated exchange between {participant_a} and "
                f"{participant_b}: retain only claims backed by evidence refs {refs or ['none']}; "
                f"unresolved conflict topic: {safe_topic[:300]}"
            )

        if session.in_transaction():
            await session.rollback()
        now = utc_now()
        row = AgentMessage(
            id=_generate_message_id(),
            job_id=job_id,
            task_id=task_id,
            sender="Lead",
            recipient="all",
            message_type=MessageType.ADJUDICATION.value,
            content=redact_secrets(adj_text, secrets_list)[:4000],
            evidence_refs_json=refs,
            created_at=now,
        )
        async with begin_write_transaction(session):
            session.add(row)
            session.add(
                JobEvent(
                    job_id=job_id,
                    event_type="LEAD_ADJUDICATION",
                    message=(
                        f"Lead adjudicated exchange between {participant_a} and {participant_b}"
                    ),
                    metadata_json={
                        "participants": [participant_a, participant_b],
                        "message_id": row.id,
                    },
                    created_at=now,
                )
            )
        return _to_envelope(row)

    async def send_message(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        sender: str,
        recipient: str,
        message_type: MessageType,
        content: str,
        task_id: str | None = None,
        evidence_refs: list[str] | None = None,
        auto_adjudicate_on_loop: bool = True,
    ) -> SendMessageOutcome:
        """Validate job caps & pair loop rules, persist typed message, or escalate to Lead."""
        clean_sender = sender.strip()
        clean_recipient = recipient.strip()
        if not clean_sender or not clean_recipient:
            raise ValueError("sender and recipient must be non-empty.")

        secrets_list = self._settings.active_secrets()
        safe_content = redact_secrets(content.strip(), secrets_list)[:4000]
        if not safe_content:
            raise ValueError("Message content must not be empty.")
        refs = list(dict.fromkeys(evidence_refs or []))
        now = utc_now()
        use_for_update = get_dialect_name(session) != "sqlite"

        escalated_row: AgentMessage | None = None
        async with begin_write_transaction(session):
            job_stmt = select(Job).where(Job.id == job_id)
            if use_for_update:
                job_stmt = job_stmt.with_for_update()
            job = (await session.execute(job_stmt)).scalar_one_or_none()
            if job is None:
                raise KeyError(f"Job not found for message delivery: {job_id}")

            existing_rows = (
                await session.execute(
                    select(AgentMessage)
                    .where(AgentMessage.job_id == job_id)
                    .order_by(AgentMessage.created_at.asc(), AgentMessage.id.asc())
                )
            ).scalars().all()

            if len(existing_rows) >= self._settings.max_messages_per_job:
                raise MessageCapExceededError(
                    f"Job '{job_id}' exceeded max_messages_per_job="
                    f"{self._settings.max_messages_per_job}."
                )

            if message_type.value in _INTERACTIVE_TYPES:
                pair_target = tuple(sorted((clean_sender, clean_recipient)))
                pair_exchanges = sum(
                    1
                    for m in existing_rows
                    if m.message_type in _INTERACTIVE_TYPES
                    and tuple(sorted((m.sender, m.recipient))) == pair_target
                )
                same_sender_repeats = sum(
                    1
                    for m in existing_rows
                    if m.message_type in _INTERACTIVE_TYPES and m.sender == clean_sender
                )
                if (
                    pair_exchanges >= self._settings.max_pair_exchanges
                    or same_sender_repeats >= self._settings.max_pair_exchanges * 2
                ):
                    if not auto_adjudicate_on_loop:
                        raise PairLoopDetectedError(
                            f"Interactive loop cap ({self._settings.max_pair_exchanges}) reached "
                            f"between '{clean_sender}' and '{clean_recipient}'."
                        )
                    escalated_row = AgentMessage(
                        id=_generate_message_id(),
                        job_id=job_id,
                        task_id=task_id,
                        sender=clean_sender,
                        recipient="Lead",
                        message_type=MessageType.ESCALATION.value,
                        content=(
                            f"Loop cap ({self._settings.max_pair_exchanges}) reached between "
                            f"{clean_sender} and {clean_recipient}. Last message: "
                            f"{safe_content[:400]}"
                        ),
                        evidence_refs_json=refs,
                        created_at=now,
                    )
                    session.add(escalated_row)
                    session.add(
                        JobEvent(
                            job_id=job_id,
                            event_type="MESSAGE_LOOP_ESCALATED",
                            message=(
                                "Escalated pair loop "
                                f"({clean_sender} <-> {clean_recipient}) to Lead"
                            ),
                            metadata_json={
                                "sender": clean_sender,
                                "recipient": clean_recipient,
                                "pair_exchanges": pair_exchanges,
                            },
                            created_at=now,
                        )
                    )

            if escalated_row is None:
                row = AgentMessage(
                    id=_generate_message_id(),
                    job_id=job_id,
                    task_id=task_id,
                    sender=clean_sender,
                    recipient=clean_recipient,
                    message_type=message_type.value,
                    content=safe_content,
                    evidence_refs_json=refs,
                    created_at=now,
                )
                session.add(row)
                return SendMessageOutcome(
                    delivered=True,
                    escalated=False,
                    loop_cap_triggered=False,
                    message=_to_envelope(row),
                )

        # Escalated outside write transaction -> run Lead Adjudication cleanly.
        assert escalated_row is not None
        adj_env = await self.adjudicate_dispute(
            session,
            job_id=job_id,
            participant_a=clean_sender,
            participant_b=clean_recipient,
            topic_summary=safe_content,
            evidence_refs=refs,
            task_id=task_id,
        )
        return SendMessageOutcome(
            delivered=False,
            escalated=True,
            loop_cap_triggered=True,
            message=_to_envelope(escalated_row),
            adjudication_message=adj_env,
        )

    async def list_messages(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        message_type: MessageType | None = None,
    ) -> list[AgentMessageEnvelope]:
        """Return typed messages strictly scoped to `job_id`."""
        was_clean = not session.in_transaction()
        stmt = (
            select(AgentMessage)
            .where(AgentMessage.job_id == job_id)
            .order_by(AgentMessage.created_at.asc(), AgentMessage.id.asc())
        )
        if message_type is not None:
            stmt = stmt.where(AgentMessage.message_type == message_type.value)
        rows = (await session.execute(stmt)).scalars().all()
        result = [_to_envelope(r) for r in rows]
        if was_clean and session.in_transaction():
            await session.rollback()
        return result

    async def count_messages(self, session: AsyncSession, *, job_id: str) -> int:
        """Count total persisted messages strictly scoped to `job_id`."""
        was_clean = not session.in_transaction()
        count = int(
            (
                await session.execute(
                    select(func.count(AgentMessage.id)).where(AgentMessage.job_id == job_id)
                )
            ).scalar_one()
        )
        if was_clean and session.in_transaction():
            await session.rollback()
        return count
