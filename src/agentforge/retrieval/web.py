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


