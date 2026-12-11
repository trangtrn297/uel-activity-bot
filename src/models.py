"""Core data models and URL/ID normalization utilities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import re
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_QUERY_PARAMS = frozenset({"fbclid", "mibextid", "ref"})
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass
class PostItem:
    """Normalized post or announcement item retrieved from a monitored source."""

    id: str
    source_id: str
    source_name: str
    title: str
    content: str
    url: str
    published_at: Optional[datetime] = None
    deadline_at: Optional[datetime] = None
    has_time_in_deadline: bool = False
    is_expired_flag: bool = False
    extra_meta: Optional[dict[str, Any]] = None


@dataclass
class MatchResult:
    """Result of evaluating a PostItem against relevance rules and optional AI."""

    matched: bool
    categories: list[str]
    matched_keywords: list[str]
    score: int
    summary: str
    reason: str
    used_ai: bool = False
    deadline_str: Optional[str] = None


def canonicalize_url(url: str) -> str:
    """Normalize a URL by removing tracking parameters, fragments, and trailing slashes."""
    if not url:
        return ""
    stripped = url.strip()
    if not stripped:
        return ""

    parts = urlsplit(stripped)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()

    path = parts.path
    if netloc:
        if not path or path == "/":
            path = "/"
        else:
            path = path.rstrip("/") or "/"
    else:
        if path != "/":
            path = path.rstrip("/")

    filtered_params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    query = urlencode(filtered_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def _is_tracking_param(name: str) -> bool:
    lowered = name.lower()
    return lowered in _TRACKING_QUERY_PARAMS or lowered.startswith("utm_")


def make_post_id(source_id: str, raw_id: Optional[str], url: str, title: str) -> str:
    """Build a deterministic 16-character SHA-256 hex identifier for a post."""
    canonical = canonicalize_url(url)
    if canonical:
        identity = canonical
    elif raw_id and raw_id.strip():
        identity = raw_id.strip()
    else:
        identity = _WHITESPACE_RE.sub(" ", title).strip().lower()

    payload = f"{source_id}:{identity}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]
