"""Cryptographically strong CSPRNG identifiers for jobs, calls, and workers."""

from __future__ import annotations

import secrets


def generate_job_id() -> str:
    """Generate a 192-bit CSPRNG bearer-style capability job identifier."""
    return secrets.token_urlsafe(24)


def generate_call_id() -> str:
    """Generate a unique 128-bit CSPRNG provider-call identifier."""
    return f"call_{secrets.token_urlsafe(16)}"


def generate_worker_id() -> str:
    """Generate a unique ephemeral worker identifier."""
    return f"wrk_{secrets.token_urlsafe(8)}"
