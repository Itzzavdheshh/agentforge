"""HTML text sanitization/extraction and optional Tavily search client (Milestone 3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx
from bs4 import BeautifulSoup, Comment, Tag

from agentforge.config import Settings, redact_secrets
from agentforge.retrieval.ssrf import FetchedHttpDocument, SSRFBlockedError, validate_url_syntax

_HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:;|$)",
    re.IGNORECASE,
)
_DECOMPOSE_TAGS = ("script", "style", "noscript", "template", "iframe", "svg", "canvas")


def _normalize_whitespace(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def extract_clean_text_from_html(
    html: str, *, max_chars: int = 50_000
) -> tuple[str | None, str, bool]:
    """Strip scripts/styles/hidden elements and extract clean readable text and page title."""
    soup = BeautifulSoup(html, "html.parser")

    raw_title = soup.title.get_text(" ", strip=True) if soup.title is not None else ""
    title = " ".join(raw_title.split()) or None

    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    for tag_name in _DECOMPOSE_TAGS:
        for el in soup.find_all(tag_name):
            el.decompose()

    # Remove hidden DOM elements often abused for prompt-injection smuggling.
    for el in list(soup.find_all(True)):
        if not isinstance(el, Tag) or el.attrs is None:
            continue
        if el.has_attr("hidden") or str(el.get("aria-hidden", "")).lower() == "true":
            el.decompose()
            continue
        style = str(el.get("style", ""))
        if style and _HIDDEN_STYLE_RE.search(style):
            el.decompose()

    raw_text = soup.get_text(separator="\n")
    normalized = _normalize_whitespace(raw_text)
    if len(normalized) > max_chars:
        return title, normalized[:max_chars], True
    return title, normalized, False


def extract_clean_text(
    document: FetchedHttpDocument, *, max_chars: int = 50_000
) -> tuple[str | None, str, bool]:
    """Extract clean readable text from HTML or plain/JSON/markdown HTTP documents."""
    if document.content_type in ("text/html", "application/xhtml+xml"):
        return extract_clean_text_from_html(document.text, max_chars=max_chars)

    normalized = _normalize_whitespace(document.text)
    if len(normalized) > max_chars:
        return None, normalized[:max_chars], True
    return None, normalized, False


@dataclass(frozen=True, slots=True)
class WebSearchHit:
    """Validated search hit with SSRF-checked URL."""

    title: str
    url: str
    snippet: str
    score: float | None
    provider: str


@dataclass(frozen=True, slots=True)
class WebSearchResponse:
    """Structured web-search output gracefully representing configured vs disabled state."""

    query: str
    available: bool
    provider: str
    hits: tuple[WebSearchHit, ...]
    detail: str


class WebSearchError(RuntimeError):
    """Raised when live web search fails unexpectedly."""


class WebSearchClient:
    """Modular web-search adapter supporting Tavily when configured and clean degradation."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings or Settings()
        self._transport = transport

    async def search(self, query: str, *, max_results: int = 5) -> WebSearchResponse:
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("Search query must not be empty.")
        bounded_results = max(1, min(max_results, 10))

        key = self._settings.tavily_api_key
        if key is None or not key.get_secret_value().strip():
            return WebSearchResponse(
                query=cleaned_query,
                available=False,
                provider="none",
                hits=(),
                detail=(
                    "AGENTFORGE_TAVILY_API_KEY is not configured; live web search is disabled."
                ),
            )

        secrets = self._settings.active_secrets()
        payload = {
            "api_key": key.get_secret_value(),
            "query": cleaned_query,
            "max_results": bounded_results,
            "include_answer": False,
            "include_raw_content": False,
        }
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._settings.tavily_search_timeout_seconds,
                trust_env=False,
            ) as client:
                resp = await client.post("https://api.tavily.com/search", json=payload)
                resp.raise_for_status()
                body: dict[str, Any] = resp.json()
        except Exception as exc:
            safe_msg = redact_secrets(str(exc), secrets)
            raise WebSearchError(f"Tavily search request failed: {safe_msg}") from exc

        hits: list[WebSearchHit] = []
        for raw_item in body.get("results", []):
            raw_url = str(raw_item.get("url", "")).strip()
            if not raw_url:
                continue
            try:
                _scheme, _host, _port, normalized_url = validate_url_syntax(raw_url)
            except SSRFBlockedError:
                continue
            hits.append(
                WebSearchHit(
                    title=str(raw_item.get("title", "")).strip()[:300],
                    url=normalized_url,
                    snippet=_normalize_whitespace(str(raw_item.get("content", "")))[:2000],
                    score=float(raw_item["score"]) if raw_item.get("score") is not None else None,
                    provider="tavily",
                )
            )

        return WebSearchResponse(
            query=cleaned_query,
            available=True,
            provider="tavily",
            hits=tuple(hits),
            detail=f"Retrieved {len(hits)} validated search results.",
        )
