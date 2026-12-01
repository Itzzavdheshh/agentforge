"""SSRF-hardened URL validation, DNS-rebinding-safe transport, and bounded streaming HTTP client."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend
from httpcore._backends.base import SOCKET_OPTION, AsyncNetworkBackend, AsyncNetworkStream

from agentforge.config import Settings

DNSResolver = Callable[[str, int], Awaitable[list[str]]]
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

ALLOWED_SCHEMES = frozenset({"http", "https"})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
ALLOWED_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "text/plain",
        "text/markdown",
        "text/xml",
        "application/xhtml+xml",
        "application/json",
        "application/xml",
    }
)

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".arpa",
)

_BLOCKED_IPV4_NETWORKS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),  # CGNAT
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),  # Link-local & cloud metadata
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.88.99.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)


class SSRFBlockedError(ValueError):
    """Raised when a URL, hostname, resolved IP, or redirect violates SSRF protections."""


class FetchError(RuntimeError):
    """Base error for bounded HTTP fetch failures."""


class FetchSizeExceededError(FetchError):
    """Raised when response body exceeds configured maximum byte limit."""


class FetchTimeoutError(FetchError):
    """Raised when request setup, streaming, or total duration exceeds timeout bounds."""


class FetchContentTypeError(FetchError):
    """Raised when remote Content-Type is outside the permitted text/document allowlist."""


@dataclass(frozen=True, slots=True)
class ValidatedTarget:
    """Sanitized URL paired with its validated public IP tuple."""

    normalized_url: str
    scheme: str
    host: str
    port: int
    resolved_ips: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FetchedHttpDocument:
    """Validated response payload retrieved within SSRF, size, and timeout limits."""

    final_url: str
    status_code: int
    content_type: str
    encoding: str
    body_bytes: bytes
    text: str
    resolved_ip: str
    redirect_count: int


def validate_ip_address(raw_ip: str) -> IPAddress:
    """Ensure IP string is a canonical globally routable public IP (blocking internal/mapped)."""
    if "%" in raw_ip:
        raise SSRFBlockedError(f"Zone-scoped IP address rejected: {raw_ip}")
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError as exc:
        raise SSRFBlockedError(f"Invalid IP address: {raw_ip}") from exc

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            validate_ip_address(str(addr.ipv4_mapped))
            raise SSRFBlockedError(f"IPv4-mapped IPv6 address rejected: {raw_ip}")
        if addr.sixtofour is not None or addr.teredo is not None:
            raise SSRFBlockedError(f"Tunnelled IPv6 address rejected: {raw_ip}")
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or addr.is_site_local
            or not addr.is_global
        ):
            raise SSRFBlockedError(f"Non-public IPv6 address rejected: {addr}")
        return addr

    for blocked in _BLOCKED_IPV4_NETWORKS:
        if addr in blocked:
            raise SSRFBlockedError(f"Blocked non-public IPv4 address rejected: {addr}")
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        raise SSRFBlockedError(f"Non-public IPv4 address rejected: {addr}")
    return addr


async def system_dns_resolve(host: str, port: int) -> list[str]:
    """Resolve host A/AAAA records asynchronously via loop.getaddrinfo."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            host,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise FetchError(f"DNS lookup failed for {host}: {exc}") from exc

    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        raw = str(sockaddr[0])
        if raw not in ips:
            ips.append(raw)
    if not ips:
        raise SSRFBlockedError(f"DNS resolution yielded no addresses for {host}")
    return ips


def validate_url_syntax(raw_url: str) -> tuple[str, str, int, str]:
    """Validate URL syntax, scheme, host, credentials, and normalize fragment away."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise SSRFBlockedError("URL must not be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise SSRFBlockedError("URL contains control characters.")

    try:
        parsed = urlsplit(cleaned)
        raw_host = parsed.hostname
    except ValueError as exc:
        raise SSRFBlockedError(f"Malformed URL syntax: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFBlockedError(f"Unsupported or blocked URL scheme: '{parsed.scheme}'")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SSRFBlockedError("Embedded URL credentials are not allowed.")
    if "\\" in parsed.netloc:
        raise SSRFBlockedError("Malformed URL authority containing backslash.")

    if not raw_host:
        raise SSRFBlockedError("URL is missing a valid hostname.")

    host = raw_host.rstrip(".").lower()
    if not host or ".." in host or any(ch.isspace() for ch in host):
        raise SSRFBlockedError(f"Malformed hostname rejected: '{raw_host}'")

    if host in _BLOCKED_HOSTNAMES or any(host.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise SSRFBlockedError(f"Blocked internal/metadata hostname: '{host}'")

    try:
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SSRFBlockedError(f"Invalid port in URL: {exc}") from exc
    if not (1 <= port <= 65535):
        raise SSRFBlockedError(f"Port out of valid range: {port}")

    # Check numeric/obfuscated IPv4 aliases (decimal int, hex 0x7f000001, octal, short forms).
    is_canonical_ip = False
    try:
        addr = validate_ip_address(host)
        is_canonical_ip = True
        canonical_host = f"[{addr}]" if isinstance(addr, ipaddress.IPv6Address) else str(addr)
    except SSRFBlockedError as exc:
        # Distinguish syntactically non-IP hostnames from blocked IP literals.
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            pass
        else:
            raise exc from exc

    if not is_canonical_ip:
        try:
            packed = socket.inet_aton(host)
        except OSError:
            canonical_host = host
        else:
            ipv4 = ipaddress.IPv4Address(packed)
            validate_ip_address(str(ipv4))
            if host != str(ipv4):
                raise SSRFBlockedError(f"Non-canonical obfuscated IP host rejected: '{host}'")
            canonical_host = str(ipv4)

    default_port = 443 if scheme == "https" else 80
    netloc = canonical_host if port == default_port else f"{canonical_host}:{port}"
    path = parsed.path or "/"
    normalized = urlunsplit((scheme, netloc, path, parsed.query, ""))
    return scheme, host, port, normalized


async def resolve_and_validate_host(
    host: str,
    port: int,
    resolver: DNSResolver,
) -> tuple[str, ...]:
    """Resolve host and verify EVERY returned A/AAAA record is strictly public."""
    try:
        addr = validate_ip_address(host)
        return (str(addr),)
    except SSRFBlockedError:
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            pass
        else:
            raise

    ips = await resolver(host, port)
    if not ips:
        raise SSRFBlockedError(f"No IP records resolved for '{host}'")
    validated: list[str] = []
    for raw_ip in ips:
        checked = str(validate_ip_address(raw_ip))
        if checked not in validated:
            validated.append(checked)
    return tuple(validated)


async def validate_and_resolve_url(
    raw_url: str,
    *,
    resolver: DNSResolver = system_dns_resolve,
) -> ValidatedTarget:
    """Validate URL syntax and confirm all resolved DNS targets are public IPs."""
    scheme, host, port, normalized = validate_url_syntax(raw_url)
    resolved_ips = await resolve_and_validate_host(host, port, resolver)
    return ValidatedTarget(
        normalized_url=normalized,
        scheme=scheme,
        host=host,
        port=port,
        resolved_ips=resolved_ips,
    )


class SSRFSafeNetworkBackend(AsyncNetworkBackend):
    """httpcore network backend connecting physically to validated IPs to stop DNS rebinding."""

    def __init__(
        self,
        *,
        resolver: DNSResolver = system_dns_resolve,
        delegate: AsyncNetworkBackend | None = None,
    ) -> None:
        self._resolver = resolver
        self._delegate = delegate or AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        """Re-validate DNS at connect time and open TCP socket directly to a verified IP."""
        clean_host = host.rstrip(".").lower()
        if clean_host in _BLOCKED_HOSTNAMES or any(
            clean_host.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES
        ):
            raise SSRFBlockedError(f"Blocked internal hostname at TCP connect: '{host}'")

        verified_ips = await resolve_and_validate_host(clean_host, port, self._resolver)
        target_ip = verified_ips[0]
        return await self._delegate.connect_tcp(
            target_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        raise SSRFBlockedError("Unix domain socket connections are disabled for web retrieval.")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


class _HttpxCoreAsyncStream(httpx.AsyncByteStream):
    def __init__(self, core_stream: AsyncIterator[bytes] | Any) -> None:
        self._core_stream = core_stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._core_stream:
            yield chunk

    async def aclose(self) -> None:
        if hasattr(self._core_stream, "aclose"):
            await self._core_stream.aclose()


class SSRFSafeHTTPTransport(httpx.AsyncBaseTransport):
    """Custom httpx AsyncBaseTransport routing connections exclusively through SSRF-safe pool."""

    def __init__(
        self,
        *,
        resolver: DNSResolver = system_dns_resolve,
        limits: httpx.Limits | None = None,
        ssl_context: ssl.SSLContext | None = None,
        network_backend: AsyncNetworkBackend | None = None,
    ) -> None:
        active_limits = limits or httpx.Limits(max_connections=10, max_keepalive_connections=0)
        ctx = ssl_context or httpx.create_ssl_context(verify=True, trust_env=False)
        backend = network_backend or SSRFSafeNetworkBackend(resolver=resolver)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ctx,
            max_connections=active_limits.max_connections,
            max_keepalive_connections=active_limits.max_keepalive_connections,
            keepalive_expiry=active_limits.keepalive_expiry,
            http1=True,
            http2=False,
            retries=0,
            network_backend=backend,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            core_resp = await self._pool.handle_async_request(core_req)
        except SSRFBlockedError:
            raise
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
            raise httpx.TransportError(str(exc)) from exc

        return httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_HttpxCoreAsyncStream(core_resp.stream),
            extensions=core_resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _parse_content_type(raw_header: str | None) -> str:
    if not raw_header:
        return "text/plain"
    return raw_header.split(";", 1)[0].strip().lower()


class SafeHttpFetcher:
    """SSRF-guarded async HTTP document fetcher with hop validation and streaming limits."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        resolver: DNSResolver = system_dns_resolve,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings or Settings()
        self._resolver = resolver
        self._injected_transport = transport

    async def fetch(self, raw_url: str) -> FetchedHttpDocument:
        """Fetch an external HTTP(S) document cleanly within SSRF, hop, byte, and time caps."""
        transport = self._injected_transport or SSRFSafeHTTPTransport(resolver=self._resolver)
        owns_transport = self._injected_transport is None
        timeout = httpx.Timeout(
            connect=self._settings.ssrf_connect_timeout_seconds,
            read=self._settings.ssrf_read_timeout_seconds,
            write=self._settings.ssrf_connect_timeout_seconds,
            pool=self._settings.ssrf_connect_timeout_seconds,
        )

        current_url = raw_url
        redirect_count = 0
        entered_client = False
        try:
            async with (
                asyncio.timeout(self._settings.ssrf_total_timeout_seconds),
                httpx.AsyncClient(
                    transport=transport,
                    timeout=timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
            ):
                entered_client = True
                for _hop in range(self._settings.ssrf_max_redirects + 1):
                    target = await validate_and_resolve_url(current_url, resolver=self._resolver)
                    async with client.stream(
                        "GET",
                        target.normalized_url,
                        headers={
                            "User-Agent": "AgentForge/0.1 (Verified-Research)",
                            "Accept": (
                                "text/html,application/xhtml+xml,"
                                "text/plain,application/json;q=0.9"
                            ),
                        },
                    ) as resp:
                        if resp.status_code in REDIRECT_STATUSES:
                            if redirect_count >= self._settings.ssrf_max_redirects:
                                max_redir = self._settings.ssrf_max_redirects
                                raise FetchError(
                                    f"Redirect limit exceeded ({max_redir})."
                                )
                            location = resp.headers.get("location")
                            if not location:
                                raise FetchError("Redirect response missing Location header.")
                            current_url = urljoin(target.normalized_url, location.strip())
                            redirect_count += 1
                            continue

                        if resp.status_code < 200 or resp.status_code >= 300:
                            raise FetchError(f"Remote server returned HTTP {resp.status_code}.")

                        ctype = _parse_content_type(resp.headers.get("content-type"))
                        if ctype not in ALLOWED_CONTENT_TYPES:
                            raise FetchContentTypeError(
                                f"Disallowed content type '{ctype}' from {target.host}"
                            )

                        content_len_hdr = resp.headers.get("content-length")
                        if content_len_hdr is not None:
                            try:
                                declared_len = int(content_len_hdr)
                            except ValueError:
                                declared_len = -1
                            if declared_len > self._settings.ssrf_max_response_bytes:
                                raise FetchSizeExceededError(
                                    f"Declared Content-Length {declared_len} exceeds limit "
                                    f"({self._settings.ssrf_max_response_bytes} bytes)."
                                )

                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > self._settings.ssrf_max_response_bytes:
                                limit_b = self._settings.ssrf_max_response_bytes
                                raise FetchSizeExceededError(
                                    f"Streamed body exceeded {limit_b} bytes limit."
                                )

                        body = bytes(buf)
                        encoding = resp.encoding or "utf-8"
                        text = body.decode(encoding, errors="replace")
                        return FetchedHttpDocument(
                            final_url=target.normalized_url,
                            status_code=resp.status_code,
                            content_type=ctype,
                            encoding=encoding,
                            body_bytes=body,
                            text=text,
                            resolved_ip=target.resolved_ips[0],
                            redirect_count=redirect_count,
                        )

                raise FetchError("Maximum redirect hops exceeded.")
        except TimeoutError as exc:
            raise FetchTimeoutError(
                f"Request exceeded total fetch budget of "
                f"{self._settings.ssrf_total_timeout_seconds}s."
            ) from exc
        except httpx.TimeoutException as exc:
            raise FetchTimeoutError(f"HTTP fetch timed out: {exc}") from exc
        finally:
            if owns_transport and not entered_client:
                await transport.aclose()
