"""Strict Host and Origin validation middleware protecting the MCP ASGI surface."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)


def _parse_host_port(authority: str) -> tuple[str, int | None] | None:
    """Parse an HTTP authority (`host` or `host:port` or `[ipv6]:port`) strictly."""
    cleaned = authority.strip().lower()
    if not cleaned or any(ch.isspace() or ch in "/\\@?#" for ch in cleaned):
        return None

    if cleaned.startswith("["):
        closing = cleaned.find("]")
        if closing == -1:
            return None
        host = cleaned[: closing + 1]
        rest = cleaned[closing + 1 :]
        if not rest:
            return host, None
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
        if not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None

    if ":" in cleaned:
        host, sep, port_str = cleaned.rpartition(":")
        if not host or ":" in host or not sep or not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None

    return cleaned, None


def is_host_allowed(host_header: str | None, allowed_hosts: list[str]) -> bool:
    """Return True only if Host strictly matches an allowed exact or `host:*` pattern."""
    if not host_header:
        return False
    parsed = _parse_host_port(host_header)
    if parsed is None:
        return False
    req_host, req_port = parsed

    for pattern in allowed_hosts:
        normalized = pattern.strip().lower()
        if normalized.endswith(":*"):
            pattern_host = normalized[:-2]
            if req_host == pattern_host and req_port is not None:
                return True
        else:
            pattern_parsed = _parse_host_port(normalized)
            if pattern_parsed is not None and (req_host, req_port) == pattern_parsed:
                return True
    return False


def is_origin_allowed(origin_header: str | None, allowed_origins: list[str]) -> bool:
    """Return True if Origin is absent (non-browser client) or strictly matches allowed origins."""
    if origin_header is None:
        return True
    stripped = origin_header.strip()
    if not stripped or stripped.lower() == "null":
        return False

    try:
        split = urlsplit(stripped)
    except ValueError:
        return False

    if split.scheme not in ("http", "https") or not split.netloc:
        return False
    if split.path not in ("", "/") or split.query or split.fragment:
        return False
    parsed_origin_authority = _parse_host_port(split.netloc)
    if parsed_origin_authority is None:
        return False
    req_scheme = split.scheme.lower()
    req_host, req_port = parsed_origin_authority

    for pattern in allowed_origins:
        pat = pattern.strip().lower()
        if "://" not in pat:
            continue
        pat_scheme, _, pat_rest = pat.partition("://")
        if req_scheme != pat_scheme:
            continue
        if pat_rest.endswith(":*"):
            pat_host = pat_rest[:-2]
            if req_host == pat_host and req_port is not None:
                return True
        else:
            pat_authority = _parse_host_port(pat_rest)
            if pat_authority is not None and (req_host, req_port) == pat_authority:
                return True
    return False


class StrictHostOriginMiddleware:
    """Enforce exact RFC-aware Host (421) and Origin (403) checks before MCP handling."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: list[str],
        allowed_origins: list[str],
        enabled: bool = True,
    ) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.allowed_origins = allowed_origins
        self.enabled = enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host_values = headers.getlist("host")
        if len(host_values) != 1 or not is_host_allowed(host_values[0], self.allowed_hosts):
            logger.warning(
                "Rejected MCP request due to missing, duplicate, or disallowed Host header"
            )
            response = Response("Invalid Host header", status_code=421)
            await response(scope, receive, send)
            return

        origin_values = headers.getlist("origin")
        origin_invalid = len(origin_values) > 1 or (
            len(origin_values) == 1
            and not is_origin_allowed(origin_values[0], self.allowed_origins)
        )
        if origin_invalid:
            logger.warning("Rejected MCP request due to duplicate or disallowed Origin header")
            response = Response("Invalid Origin header", status_code=403)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
