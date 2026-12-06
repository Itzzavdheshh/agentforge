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


    return dash
