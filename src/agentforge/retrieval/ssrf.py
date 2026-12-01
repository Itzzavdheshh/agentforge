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


