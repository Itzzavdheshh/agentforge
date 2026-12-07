"""Asynchronous background dispatcher driving multi-agent & single-agent queued jobs."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from contextlib import suppress

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentforge.config import Settings, redact_secrets
from agentforge.jobs.queue import JobQueueService
from agentforge.jobs.worker import DurableWorker, WorkerExecutionResult
from agentforge.llm import create_llm_provider
from agentforge.llm.base import LLMProvider
from agentforge.orchestration.baseline import SingleAgentBaseline
from agentforge.orchestration.pipeline import ResearchPipeline
from agentforge.retrieval.store import SourceStore
from agentforge.storage.enums import JobStatus
from agentforge.storage.models import Job
from agentforge.tools.registry import CapabilityRegistry, create_default_registry

logger = logging.getLogger(__name__)


class BackgroundJobDispatcher:
    """Runs startup recovery and dispatches queued jobs asynchronously up to max_active_jobs."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        llm: LLMProvider | None = None,
        registry: CapabilityRegistry | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._queue = JobQueueService(settings)
        self._source_store = SourceStore(settings)
        self._llm: LLMProvider = llm or create_llm_provider(settings)
        self._registry: CapabilityRegistry = registry or create_default_registry(
            settings=settings, source_store=self._source_store
        )
        self._pipeline = ResearchPipeline(
            settings=settings,
            session_factory=session_factory,
            llm=self._llm,
            registry=self._registry,
            source_store=self._source_store,
        )
        self._baseline = SingleAgentBaseline(
            settings=settings,
            session_factory=session_factory,
            llm=self._llm,
            registry=self._registry,
            source_store=self._source_store,
        )
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._semaphore = asyncio.Semaphore(settings.max_active_jobs)
        self._in_flight: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None

    async def _handle_claimed_job(self, session: AsyncSession, job: Job) -> WorkerExecutionResult:
        if job.mode == "single_agent":
            return await self._baseline.run_job(session, job)
        return await self._pipeline.run_job(session, job)

    async def _run_worker_slot(self, worker_idx: int) -> None:
        worker_id = f"bg_wrk_{worker_idx}_{secrets.token_hex(4)}"
        worker = DurableWorker(
            worker_id=worker_id,
            session_factory=self._session_factory,
            settings=self._settings,
            handler=self._handle_claimed_job,
            initial_status=JobStatus.EXECUTING,
        )
        async with self._semaphore:
            try:
                while not self._stop_event.is_set():
                    processed = await worker.process_one_job()
                    if processed is None:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                safe_err = redact_secrets(str(exc), self._settings.active_secrets())
                logger.warning(
                    "Background worker %s encountered job error: %s", worker_id, safe_err
                )

    async def _dispatch_loop(self) -> None:
        slot_seq = 0
        last_recovery = time.monotonic()
        recover_interval = max(0.05, min(self._settings.worker_lease_seconds / 2.0, 15.0))
        while not self._stop_event.is_set():
            try:
                now_mono = time.monotonic()
                if (now_mono - last_recovery) >= recover_interval:
                    async with self._session_factory() as rec_session:
                        recovered = await self._queue.recover_orphaned_jobs(rec_session)
                        if recovered:
                            self._wake_event.set()
                    last_recovery = now_mono

                if len(self._in_flight) < self._settings.max_active_jobs:
                    slot_seq += 1
                    task = asyncio.create_task(self._run_worker_slot(slot_seq))
                    self._in_flight.add(task)
                    task.add_done_callback(self._in_flight.discard)

                self._wake_event.clear()
                wait_timeout = min(self._settings.worker_poll_interval_seconds, recover_interval)
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=wait_timeout,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                safe_err = redact_secrets(str(exc), self._settings.active_secrets())
                logger.warning("Dispatcher loop tick error: %s", safe_err)
                await asyncio.sleep(self._settings.worker_poll_interval_seconds)

    @property
    def is_running(self) -> bool:
        """Return True only when the background dispatcher loop is actively running."""
        return (
            self._loop_task is not None
            and not self._loop_task.done()
            and not self._stop_event.is_set()
        )

    def notify_new_job(self) -> None:
        """Wake background loop immediately when a new task is enqueued."""
        self._wake_event.set()

    async def start(self) -> None:
        """Recover orphaned jobs cleanly on startup and launch background worker loop."""
        async with self._session_factory() as session:
            await self._queue.recover_orphaned_jobs(session)
        self._stop_event.clear()
        self._wake_event.set()
        self._loop_task = asyncio.create_task(self._dispatch_loop())

    async def stop(self) -> None:
        """Gracefully stop dispatcher loop and drain active tasks before DB disposal."""
        self._stop_event.set()
        self._wake_event.set()
        if self._loop_task is not None and not self._loop_task.done():
            try:
                await asyncio.wait_for(self._loop_task, timeout=1.0)
            except TimeoutError:
                self._loop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._loop_task
        if self._in_flight:
            for t in list(self._in_flight):
                if not t.done():
                    t.cancel()
            await asyncio.gather(*list(self._in_flight), return_exceptions=True)
            self._in_flight.clear()
