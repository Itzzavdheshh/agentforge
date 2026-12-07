"""Modular LLM provider abstraction, Google Gemini default, and OpenAI-compatible OSS adapter."""

from agentforge.config import Settings
from agentforge.llm.base import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    PreDispatchLocalError,
    ProviderCallError,
    ProviderHealth,
)
from agentforge.llm.gemini import GeminiProvider, classify_gemini_exception
from agentforge.llm.openai_compatible import (
    OpenAICompatibleProvider,
    classify_openai_http_exception,
)


def create_llm_provider(settings: Settings) -> LLMProvider:
    """Instantiate configured LLMProvider without altering primary Gemini default."""
    if settings.llm_provider == "openai_compatible":
        return OpenAICompatibleProvider(settings)
    return GeminiProvider(settings)


__all__ = [
    "GeminiProvider",
    "LLMProvider",
    "LLMRequest",
    "LLMResponse",
    "OpenAICompatibleProvider",
    "PreDispatchLocalError",
    "ProviderCallError",
    "ProviderHealth",
    "classify_gemini_exception",
    "classify_openai_http_exception",
    "create_llm_provider",
]
