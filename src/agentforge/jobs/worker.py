"""Lease-renewing durable worker runner supporting crash recovery and clean ownership checks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import Settings, redact_secrets
from agentforge.jobs.queue import JobQueueService
from agentforge.storage.enums import JobStatus
from agentforge.storage.models import Job


@dataclass(slots=True)
class WorkerExecutionResult:
    """Structured terminal outcome returned by multi-stage pipeline handlers."""

    status: JobStatus
    final_answer: str
    missing_gaps: list[str] = field(default_factory=list)


JobHandler = Callable[[AsyncSession, Job], Awaitable[str | WorkerExecutionResult]]


class LeaseLostError(RuntimeError):
    """Raised when a worker detects it lost lease ownership of an active job."""


class DurableWorker:
    """Executes queued jobs under lease heartbeats with safe startup orphan recovery."""

    def __init__(
        self,
        *,
        worker_id: str,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        handler: JobHandler,
        initial_status: JobStatus = JobStatus.EXECUTING,
    ) -> None:
        self.worker_id = worker_id
        self._session_factory = session_factory
        self._settings = settings
        self._queue = JobQueueService(settings)
        self._handler = handler
        self._initial_status = initial_status

    async def recover_orphans(self, *, resume_checkpointed: bool = False) -> list[dict[str, str]]:
        """Run startup/periodic orphan recovery sweep."""
        async with self._session_factory() as session:
            return await self._queue.recover_orphaned_jobs(
                session, resume_checkpointed=resume_checkpointed
            )

    async def process_one_job(self) -> str | None:
        """Claim and execute at most one queued job; return job_id if processed, else None."""
        async with self._session_factory() as session:
            job = await self._queue.claim_next_job(session, worker_id=self.worker_id)
            if job is None:
                return None

        lease_lost = asyncio.Event()
        stop_heartbeat = asyncio.Event()

        async def _heartbeat_loop() -> None:
            while not stop_heartbeat.is_set():
                try:
                    await asyncio.wait_for(
                        stop_heartbeat.wait(),
                        timeout=self._settings.worker_heartbeat_seconds,
                    )
                    break
                except TimeoutError:
                    async with self._session_factory() as hb_session:
                        still_owned = await self._queue.renew_lease(
                            hb_session,
                            job_id=job.id,
                            worker_id=self.worker_id,
                        )
                        if not still_owned:
                            lease_lost.set()
                            break

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            async with self._session_factory() as exec_session:
                entered = await self._queue.update_job_stage(
                    exec_session,
                    job_id=job.id,
                    worker_id=self.worker_id,
                    status=self._initial_status,
                )
                if not entered or lease_lost.is_set():
                    raise LeaseLostError(f"Worker {self.worker_id} lost lease for {job.id}")

                outcome = await self._handler(exec_session, job)
                if lease_lost.is_set():
                    raise LeaseLostError(f"Worker {self.worker_id} lost lease before completion")

                if isinstance(outcome, WorkerExecutionResult):
                    terminal_status = outcome.status
                    final_answer = outcome.final_answer
                    missing_gaps: list[str] | None = outcome.missing_gaps or None
                else:
                    terminal_status = JobStatus.COMPLETED
                    final_answer = outcome
                    missing_gaps = None

                updated = await self._queue.update_job_stage(
                    exec_session,
                    job_id=job.id,
                    worker_id=self.worker_id,
                    status=terminal_status,
                    final_answer=final_answer,
                    missing_gaps=missing_gaps,
                )
                if not updated:
                    raise LeaseLostError(f"Worker {self.worker_id} lost ownership before finalize")
            return job.id
        except Exception as exc:
            if not lease_lost.is_set() and not isinstance(exc, LeaseLostError):
                async with self._session_factory() as fail_session:
                    await self._queue.update_job_stage(
                        fail_session,
                        job_id=job.id,
                        worker_id=self.worker_id,
                        status=JobStatus.FAILED,
                        error_message=redact_secrets(
                            str(exc), self._settings.active_secrets()
                        )[:1000],
                    )
            raise
        finally:
            stop_heartbeat.set()
            await hb_task
