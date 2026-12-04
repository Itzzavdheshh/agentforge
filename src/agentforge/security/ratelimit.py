"""NAT-tolerant sliding-window rate limiter with trusted-proxy X-Forwarded-For defense."""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import OrderedDict, deque

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _parse_trusted_networks(
    trusted_proxies: list[str],
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in trusted_proxies:
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            nets.append(ipaddress.ip_network(cleaned, strict=False))
        except ValueError:
            continue
    return tuple(nets)


def _is_trusted_proxy(
    ip_str: str,
    trusted_nets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    if not trusted_nets:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    return any(addr in net for net in trusted_nets)


def extract_client_ip(
    peer_ip: str,
    x_forwarded_for: str | None,
    *,
    trusted_proxies: list[str],
    trusted_hops: int = 1,
) -> str:
    """Resolve client IP safely; ignore X-Forwarded-For unless peer is a trusted proxy."""
    clean_peer = peer_ip.strip() or "unknown"
    trusted_nets = _parse_trusted_networks(trusted_proxies)
    if not x_forwarded_for or not _is_trusted_proxy(clean_peer, trusted_nets):
        return clean_peer

    candidates: list[str] = []
    for part in x_forwarded_for.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            ipaddress.ip_address(token)
        except ValueError:
            return clean_peer
        candidates.append(token)

    if not candidates:
        return clean_peer

    idx = max(0, len(candidates) - max(1, trusted_hops))
    return candidates[idx]


class SlidingWindowRateLimiter:
    """Bounded async-safe sliding-window rate limiter keyed by client identity."""

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: int,
        max_tracked_keys: int = 4096,
    ) -> None:
        self._limit = max(1, limit)
        self._window = max(1, window_seconds)
        self._max_keys = max(64, max_tracked_keys)
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def allow(self, key: str, *, now: float | None = None) -> tuple[bool, int, int]:
        """Record request if within burst limit; returns `(allowed, remaining, retry_after_s)`."""
        current = time.monotonic() if now is None else now
        cutoff = current - self._window
        async with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                while len(self._buckets) >= self._max_keys:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._limit:
                retry_after = max(1, int(bucket[0] + self._window - current) + 1)
                return False, 0, retry_after

            bucket.append(current)
            remaining = max(0, self._limit - len(bucket))
            return True, remaining, 0


class RateLimitMiddleware:
    """ASGI rate-limit middleware protecting public MCP endpoints without blocking NAT bursts."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        limiter: SlidingWindowRateLimiter,
        trusted_proxy_ips: list[str],
        trusted_proxy_hops: int = 1,
        enabled: bool = True,
    ) -> None:
        self.app = app
        self._limiter = limiter
        self._trusted_proxies = list(trusted_proxy_ips)
        self._trusted_hops = trusted_proxy_hops
        self._enabled = enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client_tuple = scope.get("client")
        peer_ip = str(client_tuple[0]) if client_tuple else "unknown"
        headers = Headers(scope=scope)
        xff = headers.get("x-forwarded-for")
        client_key = extract_client_ip(
            peer_ip,
            xff,
            trusted_proxies=self._trusted_proxies,
            trusted_hops=self._trusted_hops,
        )

        allowed, remaining, retry_after = await self._limiter.allow(client_key)
        if not allowed:
            resp = Response(
                "Rate limit exceeded. Retry shortly.",
                status_code=429,
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Remaining": "0",
                },
            )
            await resp(scope, receive, send)
            return

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers") or [])
                raw_headers.append(
                    (b"x-ratelimit-remaining", str(remaining).encode("ascii"))
                )
                message["headers"] = raw_headers
            await send(message)

        await self.app(scope, receive, _send_with_headers)
