"""Scoped browser-facing dashboard API and static asset server reusing TaskApplicationService."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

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

    @dash.get("/", include_in_schema=False)
    @dash.get("/dashboard", include_in_schema=False)
    async def serve_dashboard_html() -> FileResponse:
        resp = FileResponse(_STATIC_DIR / "dashboard.html", media_type="text/html; charset=utf-8")
        _apply_security_headers(resp, is_html=True)
        return resp

    @dash.get("/dashboard/assets/dashboard.css", include_in_schema=False)
    async def serve_dashboard_css() -> FileResponse:
        resp = FileResponse(_STATIC_DIR / "dashboard.css", media_type="text/css; charset=utf-8")
        _apply_security_headers(resp, is_html=False)
        return resp

    @dash.get("/dashboard/assets/dashboard.js", include_in_schema=False)
    async def serve_dashboard_js() -> FileResponse:
        resp = FileResponse(
            _STATIC_DIR / "dashboard.js", media_type="application/javascript; charset=utf-8"
        )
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
