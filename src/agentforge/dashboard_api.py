"""Scoped browser-facing dashboard API and static asset server reusing TaskApplicationService."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.types import Receive, Scope, Send

from agentforge.config import Settings
from agentforge.task_service import (
    TaskApplicationService,
    TaskNotFoundError,
    TaskRetryConflictError,
    TaskValidationError,
)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


class DashboardSubmitTaskRequest(BaseModel):
    """Strict browser request contract for submitting a multi-agent or baseline task."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(..., min_length=3, max_length=8000)
    mode: Literal["multi_agent", "single_agent"] = "multi_agent"
    idempotency_key: str | None = Field(default=None, max_length=128)
    budget_tokens: int | None = None
    budget_usd: float | None = None


class DashboardBatchSummariesRequest(BaseModel):
    """Strict batch lookup payload for session-tracked job IDs."""

    model_config = ConfigDict(extra="forbid")

    job_ids: list[str] = Field(default_factory=list, max_length=20)


class DashboardRetryTaskRequest(BaseModel):
    """Strict browser request contract for checkpoint-preserving task retry."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=300)


def _apply_security_headers(response: Response, *, is_html: bool = False) -> None:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    if is_html:
        response.headers["Content-Security-Policy"] = _CSP_HEADER


async def _parse_csrf_protected_json(
    request: Request,
    schema: type[BaseModel],
    max_body_bytes: int,
) -> Any:
    """Enforce JSON Content-Type, Sec-Fetch-Site check, and body bounds on browser POSTs."""
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=415,
            detail="Content-Type must be application/json.",
        )

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        raise HTTPException(
            status_code=403,
            detail="Cross-site POST requests are blocked.",
        )

    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_body_bytes:
                raise HTTPException(status_code=413, detail="Request payload too large.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.") from None

    body = await request.body()
    if len(body) > max_body_bytes:
        raise HTTPException(status_code=413, detail="Request payload too large.")

    try:
        decoded = json.loads(body)
        return schema.model_validate(decoded)
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError):
        raise HTTPException(status_code=422, detail="Invalid JSON request payload.") from None


class _SSEConnectionLimiter:
    """Bounded process-local counter protecting single-worker SSE capacity."""

    def __init__(self, max_streams: int) -> None:
        self._max_streams = max(1, int(max_streams))
        self._active = 0

    @property
    def max_streams(self) -> int:
        return self._max_streams

    @property
    def active_count(self) -> int:
        return self._active

    def try_acquire(self) -> bool:
        if self._active >= self._max_streams:
            return False
        self._active += 1
        return True

    def release(self) -> None:
        if self._active > 0:
            self._active -= 1


class _SlotGuardedStreamingResponse(StreamingResponse):
    """StreamingResponse guaranteeing deterministic slot release on ASGI exit."""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        on_cleanup: Callable[[], None],
        media_type: str = "text/event-stream",
    ) -> None:
        super().__init__(content, media_type=media_type)
        self._on_cleanup = on_cleanup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_cleanup()


def create_dashboard_app(
    *,
    task_service: TaskApplicationService,
    settings: Settings,
) -> FastAPI:
    """Create the scoped FastAPI dashboard sub-application (protected by outer host/origin/RL)."""
    dash = FastAPI(
        title="AgentForge Dashboard",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    sse_limiter = _SSEConnectionLimiter(settings.max_concurrent_sse_streams)
    dash.state.sse_limiter = sse_limiter

    @dash.get("/", include_in_schema=False)
    @dash.get("/dashboard", include_in_schema=False)
    async def serve_dashboard_html() -> FileResponse:
        resp = FileResponse(_STATIC_DIR / "dashboard.html", media_type="text/html; charset=utf-8")
        _apply_security_headers(resp, is_html=True)
        return resp

    @dash.get("/dashboard/assets/{asset_path:path}", include_in_schema=False)
    async def serve_dashboard_asset(asset_path: str) -> FileResponse:
        clean_rel = asset_path.strip().lstrip("/")
        target = (_STATIC_DIR / clean_rel).resolve()
        static_root = _STATIC_DIR.resolve()
        if not target.is_relative_to(static_root) or not target.is_file():
            raise HTTPException(status_code=404, detail="Asset not found.")

        suffix = target.suffix.lower()
        if suffix == ".css":
            media_type = "text/css; charset=utf-8"
        elif suffix == ".js":
            media_type = "application/javascript; charset=utf-8"
        elif suffix == ".svg":
            media_type = "image/svg+xml; charset=utf-8"
        elif suffix == ".license":
            media_type = "text/plain; charset=utf-8"
        else:
            raise HTTPException(status_code=404, detail="Asset not found.")

        resp = FileResponse(target, media_type=media_type)
        _apply_security_headers(resp, is_html=False)
        return resp

    @dash.get("/api/overview")
    async def api_overview() -> JSONResponse:
        data = await task_service.get_dashboard_overview()
        resp = JSONResponse(data)
        _apply_security_headers(resp)
        return resp

    @dash.post("/api/tasks", status_code=201)
    async def api_submit_task(request: Request) -> JSONResponse:
        payload: DashboardSubmitTaskRequest = await _parse_csrf_protected_json(
            request, DashboardSubmitTaskRequest, settings.max_request_body_bytes
        )
        try:
            receipt = await task_service.submit_job(
                prompt=payload.prompt,
                mode=payload.mode,
                idempotency_key=payload.idempotency_key,
                budget_tokens=payload.budget_tokens,
                budget_usd=payload.budget_usd,
            )
        except TaskValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        resp = JSONResponse(receipt, status_code=201)
        _apply_security_headers(resp)
        return resp

    @dash.post("/api/tasks/summaries")
    async def api_task_summaries(request: Request) -> JSONResponse:
        payload: DashboardBatchSummariesRequest = await _parse_csrf_protected_json(
            request, DashboardBatchSummariesRequest, settings.max_request_body_bytes
        )
        items = await task_service.get_task_summaries(payload.job_ids)
        resp = JSONResponse({"tasks": items})
        _apply_security_headers(resp)
        return resp

    @dash.post("/api/tasks/{job_id}/retry", status_code=202)
    async def api_retry_task(job_id: str, request: Request) -> JSONResponse:
        payload: DashboardRetryTaskRequest = await _parse_csrf_protected_json(
            request, DashboardRetryTaskRequest, settings.max_request_body_bytes
        )
        try:
            receipt = await task_service.retry_failed_work(job_id, reason=payload.reason)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except TaskRetryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except TaskValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        resp = JSONResponse(receipt, status_code=202)
        _apply_security_headers(resp)
        return resp

    @dash.get("/api/tasks/{job_id}/status")
    async def api_task_status(job_id: str) -> JSONResponse:
        try:
            data = await task_service.get_task_status(job_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        resp = JSONResponse(data)
        _apply_security_headers(resp)
        return resp

    @dash.get("/api/tasks/{job_id}/result")
    async def api_task_result(job_id: str) -> JSONResponse:
        try:
            data = await task_service.get_task_result(job_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        resp = JSONResponse(data)
        _apply_security_headers(resp)
        return resp

    @dash.get("/api/tasks/{job_id}/trace")
    async def api_task_trace(job_id: str) -> JSONResponse:
        try:
            data = await task_service.get_task_trace(job_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        resp = JSONResponse(data)
        _apply_security_headers(resp)
        return resp

    @dash.get("/api/tasks/{job_id}/stream")
    async def api_task_stream(job_id: str, request: Request) -> StreamingResponse:
        try:
            initial_status = await task_service.get_task_status(job_id)
            initial_trace = await task_service.get_task_trace(job_id)
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

        if not sse_limiter.try_acquire():
            raise HTTPException(
                status_code=429,
                detail="Too many concurrent live SSE streams active; falling back to polling.",
            )

        released = False

        def _release_once() -> None:
            nonlocal released
            if not released:
                released = True
                sse_limiter.release()

        def _fingerprint(st: dict[str, Any], tr: dict[str, Any]) -> tuple[Any, ...]:
            evs = tr.get("events") or []
            last_ev_id = evs[-1].get("event_id") if evs else 0
            nodes_sig = tuple((n.get("node_id"), n.get("status")) for n in (tr.get("nodes") or []))
            claims_sig = tuple(
                (c.get("claim_id"), c.get("status"), c.get("revision_count"))
                for c in (tr.get("claims") or [])
            )
            return (
                st.get("status"),
                st.get("attempt_count"),
                len(evs),
                last_ev_id,
                nodes_sig,
                claims_sig,
                len(tr.get("messages") or []),
                len(tr.get("usage_ledger") or []),
            )

        async def _event_generator() -> AsyncIterator[str]:
            nonlocal initial_status, initial_trace
            try:
                st = initial_status
                tr = initial_trace
                prev_fp = _fingerprint(st, tr)
                evs = tr.get("events") or []
                ev_cursor = evs[-1].get("event_id", 0) if evs else 0
                payload = json.dumps({"status": st, "trace": tr}, separators=(",", ":"))
                yield f"id: {ev_cursor}\nevent: snapshot\ndata: {payload}\n\n"
                if st.get("is_terminal"):
                    return

                keepalive_tick = 0
                for _ in range(45):
                    if await request.is_disconnected():
                        return
                    await asyncio.sleep(1.2)
                    if await request.is_disconnected():
                        return
                    try:
                        st = await task_service.get_task_status(job_id)
                        tr = await task_service.get_task_trace(job_id)
                    except TaskNotFoundError:
                        return
                    fp = _fingerprint(st, tr)
                    if fp != prev_fp:
                        prev_fp = fp
                        keepalive_tick = 0
                        cur_evs = tr.get("events") or []
                        cur_id = cur_evs[-1].get("event_id", 0) if cur_evs else 0
                        snap = json.dumps({"status": st, "trace": tr}, separators=(",", ":"))
                        yield f"id: {cur_id}\nevent: snapshot\ndata: {snap}\n\n"
                        if st.get("is_terminal"):
                            return
                    else:
                        keepalive_tick += 1
                        if keepalive_tick >= 12:
                            keepalive_tick = 0
                            yield ": keepalive\n\n"
            finally:
                _release_once()

        try:
            resp = _SlotGuardedStreamingResponse(
                _event_generator(),
                on_cleanup=_release_once,
                media_type="text/event-stream",
            )
            _apply_security_headers(resp, is_html=False)
            resp.headers["X-Accel-Buffering"] = "no"
            return resp
        except BaseException:
            _release_once()
            raise

    @dash.get("/api/compare")
    async def api_compare_runs(
        multi_agent_job_id: str = Query(..., min_length=1, max_length=64),
        single_agent_job_id: str = Query(..., min_length=1, max_length=64),
    ) -> JSONResponse:
        try:
            data = await task_service.compare_runs(
                multi_agent_job_id=multi_agent_job_id,
                single_agent_job_id=single_agent_job_id,
            )
        except TaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        resp = JSONResponse(data)
        _apply_security_headers(resp)
        return resp

    return dash
