"""Thread/async-safe provider circuit breaker guarding against sustained upstream outages."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any


class CircuitOpenError(RuntimeError):
    """Raised when provider calls are blocked because the circuit breaker is OPEN."""


class ProviderCircuitBreaker:
    """Tracks consecutive transient/uncertain provider failures and opens during cooldown."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if failure_threshold < 1 or cooldown_seconds <= 0.0:
            raise ValueError("Invalid circuit breaker configuration")
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._clock = clock or time.monotonic
        self._lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._opened_until: float | None = None

    async def check_allowed(self) -> None:
        """Raise CircuitOpenError if currently inside an open cooldown window."""
        async with self._lock:
            if self._opened_until is None:
                return
            now = self._clock()
            if now < self._opened_until:
                remaining = round(self._opened_until - now, 2)
                raise CircuitOpenError(
                    f"Provider circuit breaker is OPEN; retry after {remaining}s cooldown."
                )
            # Cooldown expired: allow half-open probe attempt.
            self._opened_until = None

    async def record_success(self) -> None:
        """Reset failure count and close circuit on confirmed success."""
        async with self._lock:
            self._consecutive_failures = 0
            self._opened_until = None

    async def record_failure(self) -> bool:
        """Increment failure count; return True if circuit just tripped OPEN."""
        async with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._threshold:
                self._opened_until = self._clock() + self._cooldown
                return True
            return False

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def is_open(self) -> bool:
        if self._opened_until is None:
            return False
        return self._clock() < self._opened_until

    @property
    def cooldown_remaining_seconds(self) -> float:
        """Return remaining open-circuit cooldown in seconds, or 0.0 when closed."""
        if self._opened_until is None:
            return 0.0
        return max(0.0, round(self._opened_until - self._clock(), 2))

    def status_snapshot(self) -> dict[str, Any]:
        """Return non-sensitive circuit breaker readiness and cooldown metrics."""
        remaining = self.cooldown_remaining_seconds
        return {
            "is_open": remaining > 0.0,
            "cooldown_remaining_seconds": remaining,
            "consecutive_failures": self._consecutive_failures,
            "failure_threshold": self._threshold,
        }
