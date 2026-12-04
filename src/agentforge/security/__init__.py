"""Security guards: operator-only emergency stop and provider circuit breaker."""

from agentforge.security.circuit_breaker import CircuitOpenError, ProviderCircuitBreaker
from agentforge.security.operator import (
    OperatorAuthError,
    is_emergency_stop_active,
    set_emergency_stop,
)

__all__ = [
    "CircuitOpenError",
    "OperatorAuthError",
    "ProviderCircuitBreaker",
    "is_emergency_stop_active",
    "set_emergency_stop",
]
