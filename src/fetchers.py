"""Source fetchers and parsers for RSS/Atom feeds, Apify Facebook, and HTML pages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
from html.parser import HTMLParser
import json
import logging
import re
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

try:
    import requests  # type: ignore[import-untyped]
except ImportError:
    requests = None  # type: ignore[assignment]

try:
    import feedparser  # type: ignore[import-untyped]
except ImportError:
    feedparser = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup  # type: ignore[import-untyped]
except ImportError:
    BeautifulSoup = None  # type: ignore[assignment]

from .models import PostItem, canonicalize_url, make_post_id

logger = logging.getLogger(__name__)

_DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
_APIFY_FACEBOOK_ENDPOINT = (
    "https://api.apify.com/v2/acts/apify~facebook-posts-scraper/run-sync-get-dataset-items"
)
_WHITESPACE_RE = re.compile(r"\s+")
_SELECTOR_PART_RE = re.compile(
    r"^(?P<tag>[a-zA-Z0-9_-]+)?"
    r"(?:#(?P<id>[a-zA-Z0-9_-]+))?"
    r"(?P<classes>(?:\.[a-zA-Z0-9_-]+)*)"
    r"(?P<attrs>(?:\[[a-zA-Z0-9_-]+(?:=[\"']?[^\"'\]]+[\"']?)?\])*)$"
)
_ATTR_RE = re.compile(r"\[([a-zA-Z0-9_-]+)(?:=[\"']?([^\"'\]]+)[\"']?)?\]")


class _HTMLTextExtractor(HTMLParser):
    """Stdlib HTMLParser that extracts visible text while skipping script/style tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = " ".join(self._chunks)
        return _WHITESPACE_RE.sub(" ", html.unescape(raw)).strip()


def _strip_html(value: Optional[str]) -> str:
    """Strip HTML tags and unescape HTML entities into normalized plain text."""
    if not value:
        return ""
    extractor = _HTMLTextExtractor()
    extractor.feed(value)
    extractor.close()
    return extractor.get_text()


def _parse_datetime(value: Any) -> Optional[datetime]:
    """Parse RFC 2822, ISO-8601, or epoch timestamps into a UTC-aware datetime."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass

    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _http_get(url: str, headers: Optional[dict[str, str]] = None, timeout: int = 20) -> str:
    """Perform an HTTP GET request using requests when available, else urllib."""
    req_headers = {"User-Agent": _DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    if requests is not None:
        response = requests.get(url, headers=req_headers, timeout=timeout)
        response.raise_for_status()
        if not response.encoding:
            response.encoding = response.apparent_encoding or "utf-8"
        return response.text

    request = Request(url, headers=req_headers, method="GET")
    with urlopen(request, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: Optional[dict[str, str]] = None,
    timeout: int = 20,
) -> Any:
    """Perform an HTTP POST with JSON payload using requests or urllib."""
    req_headers = {
        "User-Agent": _DEFAULT_USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)

    if requests is not None:
        response = requests.post(url, json=payload, headers=req_headers, timeout=timeout)
        try:
            response.raise_for_status()
        except Exception as exc:
            raise RuntimeError(
                f"HTTP POST to {url} failed with status {response.status_code}"
            ) from exc
        return response.json()

    body = json.dumps(payload).encode("utf-8")
    request = Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urlopen(request, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            return json.loads(resp.read().decode(charset, errors="replace"))
    except HTTPError as exc:
        raise RuntimeError(f"HTTP POST to {url} failed with status {exc.code}") from exc
    except URLError as exc:
        raise RuntimeError(f"HTTP POST to {url} failed: {exc.reason}") from exc


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _child_text(element: ET.Element, names: tuple[str, ...]) -> str:
    for name in names:
        for child in element:
            if _local_name(child.tag) == name and child.text:
                text = child.text.strip()
                if text:
                    return text
    return ""


def _extract_atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        rel = (child.attrib.get("rel") or "").strip().lower()
        if href and rel in {"", "alternate"}:
            return href
        if href and not fallback:
            fallback = href
        if not href and child.text and not fallback:
            fallback = child.text.strip()
    return fallback


def parse_rss_xml(xml_text: str, source_id: str, source_name: str) -> list[PostItem]:
    """Parse RSS 2.0 or Atom XML into normalized PostItem instances."""
    if not xml_text or not xml_text.strip():
        return []

    if feedparser is not None:
        return _parse_with_feedparser(xml_text, source_id, source_name)
    return _parse_with_element_tree(xml_text, source_id, source_name)


def _parse_with_feedparser(xml_text: str, source_id: str, source_name: str) -> list[PostItem]:
    parsed = feedparser.parse(xml_text)
    items: list[PostItem] = []
    for entry in getattr(parsed, "entries", []):
        title = _strip_html(entry.get("title") or "")
        raw_url = (entry.get("link") or "").strip()
        raw_id = str(entry.get("id") or entry.get("guid") or "").strip() or None

        raw_content = ""
        content_list = entry.get("content")
        if isinstance(content_list, list) and content_list:
            first = content_list[0]
            if isinstance(first, dict):
                raw_content = first.get("value") or ""
        if not raw_content:
            raw_content = entry.get("summary") or entry.get("description") or ""
        content = _strip_html(raw_content)

        published_at = _parse_datetime(
            entry.get("published") or entry.get("updated") or entry.get("created")
        )
        if published_at is None:
            struct_time = entry.get("published_parsed") or entry.get("updated_parsed")
            if struct_time is not None:
                published_at = datetime(*struct_time[:6], tzinfo=timezone.utc)

        url = canonicalize_url(raw_url)
        post_id = make_post_id(source_id=source_id, raw_id=raw_id, url=url, title=title)
        items.append(
            PostItem(
                id=post_id,
                source_id=source_id,
                source_name=source_name,
                title=title,
                content=content,
                url=url,
                published_at=published_at,
            )
        )
    return items


def _parse_with_element_tree(xml_text: str, source_id: str, source_name: str) -> list[PostItem]:
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        logger.warning("Failed to parse XML for source %s: %s", source_id, exc)
        return []

    root_name = _local_name(root.tag).lower()
    entries: list[tuple[bool, ET.Element]] = []
    if root_name == "feed":
        for child in root:
            if _local_name(child.tag) == "entry":
                entries.append((True, child))
    else:
        for elem in root.iter():
            local = _local_name(elem.tag)
            if local == "item":
                entries.append((False, elem))
            elif local == "entry":
                entries.append((True, elem))

    items: list[PostItem] = []
    for is_atom, elem in entries:
        title = _strip_html(_child_text(elem, ("title",)))
        raw_url = _extract_atom_link(elem) if is_atom else _child_text(elem, ("link",))
        raw_id = _child_text(elem, ("id",) if is_atom else ("guid", "id")) or None

        content_raw = ""
        if is_atom:
            content_raw = _child_text(elem, ("content", "summary"))
        else:
            content_raw = _child_text(elem, ("encoded", "description", "content", "summary"))
        content = _strip_html(content_raw)

        date_raw = _child_text(
            elem,
            ("published", "updated") if is_atom else ("pubDate", "date", "published", "updated"),
        )
        published_at = _parse_datetime(date_raw)

        url = canonicalize_url(raw_url)
        post_id = make_post_id(source_id=source_id, raw_id=raw_id, url=url, title=title)
        items.append(
            PostItem(
                id=post_id,
                source_id=source_id,
                source_name=source_name,
                title=title,
                content=content,
                url=url,
                published_at=published_at,
            )
        )
    return items


def _parse_simple_selector(selector: str) -> list[dict[str, Any]]:
    """Parse a space-separated simple CSS selector for the stdlib HTML fallback."""
    tokens: list[dict[str, Any]] = []
    for part in selector.strip().split():
        if part in {">", "+", "~"}:
            continue
        match = _SELECTOR_PART_RE.match(part)
        if not match:
            continue
        tag = (match.group("tag") or "").lower() or None
        elem_id = match.group("id") or None
        classes = [c for c in (match.group("classes") or "").split(".") if c]
        attrs = [
            (attr_name.lower(), attr_val)
            for attr_name, attr_val in _ATTR_RE.findall(match.group("attrs") or "")
        ]
        tokens.append({"tag": tag, "id": elem_id, "classes": classes, "attrs": attrs})
    return tokens


def _node_matches_token(node: dict[str, Any], token: dict[str, Any]) -> bool:
    if token["tag"] and node["tag"] != token["tag"]:
        return False
    if token["id"] and node["attrs"].get("id") != token["id"]:
        return False
    node_classes = node["classes"]
    if any(cls not in node_classes for cls in token["classes"]):
        return False
    for attr_name, attr_val in token["attrs"]:
        if attr_name not in node["attrs"]:
            return False
        if attr_val is not None and node["attrs"][attr_name] != attr_val:
            return False
    return True


def _stack_matches_selector(stack: list[dict[str, Any]], tokens: list[dict[str, Any]]) -> bool:
    if not stack or not tokens:
        return False
    if not _node_matches_token(stack[-1], tokens[-1]):
        return False
    if len(tokens) == 1:
        return True
    token_idx = len(tokens) - 2
    for node in reversed(stack[:-1]):
        if _node_matches_token(node, tokens[token_idx]):
            token_idx -= 1
            if token_idx < 0:
                return True
    return False


class _StdlibLinkExtractor(HTMLParser):
    """Fallback HTML link extractor supporting simple descendant CSS selectors."""

    def __init__(self, selector_groups: list[list[dict[str, Any]]]) -> None:
        super().__init__(convert_charrefs=True)
        self._selector_groups = selector_groups
        self._stack: list[dict[str, Any]] = []
        self._active_anchor: Optional[dict[str, Any]] = None
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        node = {"tag": tag_lower, "attrs": attr_map, "classes": classes}
        self._stack.append(node)

        if tag_lower == "a" and self._active_anchor is None:
            href = attr_map.get("href", "").strip()
            if href and any(_stack_matches_selector(self._stack, grp) for grp in self._selector_groups):
                self._active_anchor = {"href": href, "chunks": [], "depth": len(self._stack)}

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if self._active_anchor is not None and len(self._stack) == self._active_anchor["depth"]:
            text = _WHITESPACE_RE.sub(" ", "".join(self._active_anchor["chunks"])).strip()
            self.links.append((self._active_anchor["href"], text))
            self._active_anchor = None

        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx]["tag"] == tag_lower:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._active_anchor is not None and data:
            self._active_anchor["chunks"].append(data)


def parse_html_links(
    html_text: str,
    base_url: str,
    source_id: str,
    source_name: str,
    link_selector: str = "a[href]",
    url_include_patterns: Optional[list[str]] = None,
) -> list[PostItem]:
    """Extract, resolve, filter, and deduplicate meaningful links from an HTML document."""
    if not html_text or not html_text.strip():
        return []

    raw_links: list[tuple[str, str]] = []
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html_text, "html.parser")
        for anchor in soup.select(link_selector or "a[href]"):
            href = anchor.get("href")
            if not isinstance(href, str) or not href.strip():
                continue
            text = _WHITESPACE_RE.sub(" ", anchor.get_text(" ", strip=True)).strip()
            raw_links.append((href.strip(), text))
    else:
        groups = [
            _parse_simple_selector(part)
            for part in (link_selector or "a[href]").split(",")
            if part.strip()
        ]
        groups = [grp for grp in groups if grp] or [_parse_simple_selector("a[href]")]
        parser = _StdlibLinkExtractor(groups)
        parser.feed(html_text)
        parser.close()
        raw_links = parser.links

    patterns = [p for p in (url_include_patterns or []) if p]
    seen_urls: set[str] = set()
    items: list[PostItem] = []

    for href, text in raw_links:
        clean_text = _WHITESPACE_RE.sub(" ", html.unescape(text)).strip()
        if len(clean_text) < 15:
            continue

        resolved = urljoin(base_url, href)
        scheme = urlsplit(resolved).scheme.lower()
        if scheme not in {"http", "https"}:
            continue

        canon_url = canonicalize_url(resolved)
        if not canon_url:
            continue

        if patterns and not any(pattern in canon_url or pattern in resolved for pattern in patterns):
            continue

        if canon_url in seen_urls:
            continue
        seen_urls.add(canon_url)

        post_id = make_post_id(source_id=source_id, raw_id=None, url=canon_url, title=clean_text)
        items.append(
            PostItem(
                id=post_id,
                source_id=source_id,
                source_name=source_name,
                title=clean_text,
                content="",
                url=canon_url,
                published_at=None,
            )
        )

    return items


def _parse_vn_datetime(value: Any) -> Optional[datetime]:
    """Parse a local Vietnam (UTC+7) datetime string into a UTC-aware datetime."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                dt = None  # type: ignore[assignment]
        if dt is None:
            return None

    vn_tz = timezone(timedelta(hours=7))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=vn_tz)
    return dt.astimezone(timezone.utc)


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def _parse_appyouth_events(
    data: Any,
    source_id: str,
    source_name: str,
    skip_full: bool = True,
) -> list[PostItem]:
    """Parse AppYouth UEL portal AJAX JSON payload into normalized PostItem instances."""
    if not isinstance(data, dict) or data.get("success") is False:
        return []

    inner = data.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("events"), list):
        events = inner["events"]
    elif isinstance(data.get("events"), list):
        events = data["events"]
    elif isinstance(inner, list):
        events = inner
    else:
        return []

    closed_statuses = (
        {"ended", "closed", "cancelled", "full"}
        if skip_full
        else {"ended", "closed", "cancelled"}
    )

    items: list[PostItem] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue

        ev_id = str(ev.get("id") or "").strip()
        raw_share = str(ev.get("share_link") or "").strip()
        if raw_share:
            raw_url = raw_share
        elif ev_id:
            raw_url = f"https://appyouth.uel.edu.vn/hoatdong/?event_id={ev_id}"
        else:
            raw_url = "https://appyouth.uel.edu.vn/hoatdong/"
        url = canonicalize_url(raw_url)

        unit = (
            str(ev.get("creator_unit") or ev.get("fanpage_name") or "").strip()
            or "Tuổi trẻ UEL"
        )
        item_source_name = f"AppYouth UEL - {unit}" if unit else source_name
        title = _strip_html(str(ev.get("event_name") or ""))

        end_raw = str(ev.get("end_time") or "").strip()
        deadline_at = _parse_vn_datetime(end_raw)
        has_time_in_deadline = bool(
            deadline_at is not None
            and end_raw
            and ":" in end_raw
            and not end_raw.endswith("00:00:00")
        )

        status = str(ev.get("status") or "").strip().lower()
        is_expired_flag = _is_truthy_flag(ev.get("is_history")) or (status in closed_statuses)

        drl_pts = ev.get("diem_ren_luyen")
        drl_crit = ev.get("drl_criteria")
        ctxh = ev.get("ctxh_days")
        location = _strip_html(str(ev.get("location") or ev.get("address") or ""))
        description = _strip_html(str(ev.get("description") or ""))

        content_parts: list[str] = [f"Đơn vị: {unit}"]
        if drl_pts not in (None, "", 0, "0", 0.0):
            crit_text = _strip_html(str(drl_crit or ""))
            if crit_text:
                content_parts.append(f"+{drl_pts} ĐRL ({crit_text})")
            else:
                content_parts.append(f"+{drl_pts} ĐRL")
        if ctxh not in (None, "", 0, "0", 0.0):
            content_parts.append(f"+{ctxh} ngày CTXH")
        if location:
            content_parts.append(f"Địa điểm: {location}")
        if end_raw:
            content_parts.append(f"Hạn đăng ký: {end_raw}")
        if description:
            content_parts.append(description)
        content = " | ".join(content_parts)

        extra_meta = {
            "drl_points": drl_pts,
            "drl_criteria": drl_crit,
            "ctxh_days": ctxh,
            "status": status,
        }
        post_id = make_post_id(source_id=source_id, raw_id=ev_id or None, url=url, title=title)
        items.append(
            PostItem(
                id=post_id,
                source_id=source_id,
                source_name=item_source_name,
                title=title,
                content=content,
                url=url,
                published_at=None,
                deadline_at=deadline_at,
                has_time_in_deadline=has_time_in_deadline,
                is_expired_flag=is_expired_flag,
                extra_meta=extra_meta,
            )
        )

    return items


def _apify_items_to_posts(
    dataset_items: Any,
    source_id: str,
    source_name: str,
) -> list[PostItem]:
    if not isinstance(dataset_items, list):
        return []

    items: list[PostItem] = []
    for entry in dataset_items:
        if not isinstance(entry, dict):
            continue
        if entry.get("error"):
            continue
        raw_url = str(
            entry.get("url")
            or entry.get("postUrl")
            or entry.get("topLevelUrl")
            or entry.get("facebookUrl")
            or ""
        ).strip()
        raw_id_val = entry.get("postId") or entry.get("id")
        raw_id = str(raw_id_val).strip() if raw_id_val is not None and str(raw_id_val).strip() else None
        item_source_name = str(entry.get("pageName") or "").strip() or source_name

        raw_text = str(
            entry.get("text") or entry.get("message") or entry.get("postText") or ""
        ).strip()
        raw_title = str(entry.get("title") or "").strip()
        if not raw_text and not raw_title:
            continue
        if raw_title:
            title = _WHITESPACE_RE.sub(" ", raw_title)
        elif raw_text:
            first_line = next((line.strip() for line in raw_text.splitlines() if line.strip()), "")
            title = first_line[:120]
        else:
            title = f"{item_source_name} post"

        content = _WHITESPACE_RE.sub(" ", raw_text).strip()
        published_at = _parse_datetime(
            entry.get("time") or entry.get("timestamp") or entry.get("publishedAt")
        )

        canon_url = canonicalize_url(raw_url)
        post_id = make_post_id(source_id=source_id, raw_id=raw_id, url=canon_url, title=title)

        post_id_num = str(entry.get("postId") or "").strip()
        fb_page_id = str(entry.get("facebookId") or entry.get("pageId") or "").strip()
        fb_page_url = str(entry.get("facebookUrl") or entry.get("inputUrl") or "").strip().rstrip("/")
        top_level_url = canonicalize_url(str(entry.get("topLevelUrl") or "").strip())

        share_candidates: list[str] = []
        raw_candidates: list[str] = []
        if fb_page_url.startswith("http") and "profile.php" not in fb_page_url and post_id_num.isdigit():
            raw_candidates.append(f"{fb_page_url}/posts/{post_id_num}")
        if top_level_url.startswith("http"):
            raw_candidates.append(top_level_url)
        if post_id_num.isdigit() and fb_page_id.isdigit():
            raw_candidates.append(
                f"https://www.facebook.com/permalink.php?story_fbid={post_id_num}&id={fb_page_id}"
            )
        if canon_url.startswith("http"):
            raw_candidates.append(canon_url)

        for cand in raw_candidates:
            if cand and cand not in share_candidates:
                share_candidates.append(cand)

        items.append(
            PostItem(
                id=post_id,
                source_id=source_id,
                source_name=item_source_name,
                title=title,
                content=content,
                url=canon_url,
                published_at=published_at,
                extra_meta={"share_candidates": share_candidates} if share_candidates else None,
            )
        )
    return items


def fetch_source(
    source: dict[str, Any],
    apify_token: Optional[str] = None,
    timeout: int = 20,
) -> list[PostItem]:
    """Fetch and normalize posts from a configured source definition."""
    source_id = str(source["id"])
    source_name = str(source.get("name") or source_id)
    source_type = source.get("type")

    if source_type == "rss":
        source_url = str(source["url"])
        xml_text = _http_get(source_url, timeout=timeout)
        return parse_rss_xml(xml_text=xml_text, source_id=source_id, source_name=source_name)

    if source_type == "appyouth_uel":
        source_url = (
            str(source.get("url") or "").strip()
            or "https://appyouth.uel.edu.vn/hoatdong/wp-admin/admin-ajax.php?action=dhs_portal_get_events"
        )
        raw_json = _http_get(source_url, timeout=timeout)
        data = json.loads(raw_json)
        skip_full = bool(source.get("skip_full", True))
        return _parse_appyouth_events(
            data=data,
            source_id=source_id,
            source_name=source_name,
            skip_full=skip_full,
        )

    if source_type == "apify_facebook":
        token = (apify_token or "").strip()
        if not token:
            logger.warning(
                "Skipping Apify Facebook source %s: missing APIFY_TOKEN", source_id
            )
            return []
        raw_urls = source.get("page_urls")
        if isinstance(raw_urls, list) and raw_urls:
            start_urls = [{"url": str(u).strip()} for u in raw_urls if str(u).strip()]
        else:
            fallback_url = str(source.get("url") or "").strip()
            start_urls = [{"url": fallback_url}] if fallback_url else []
        if not start_urls:
            raise ValueError(f"Apify Facebook source {source_id} has no url or page_urls")

        actor_id = (
            str(source.get("actor_id") or "").strip() or "apify~facebook-posts-scraper"
        ).replace("/", "~")
        apify_endpoint = (
            f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
        )

        apify_timeout = max(timeout, int(source.get("timeout", 180)))
        payload = {
            "startUrls": start_urls,
            "resultsLimit": int(source.get("results_limit", 10)),
        }
        dataset_items = _http_post_json(
            apify_endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=apify_timeout,
        )
        return _apify_items_to_posts(
            dataset_items=dataset_items,
            source_id=source_id,
            source_name=source_name,
        )

    if source_type == "html":
        source_url = str(source["url"])
        html_text = _http_get(source_url, timeout=timeout)
        return parse_html_links(
            html_text=html_text,
            base_url=source_url,
            source_id=source_id,
            source_name=source_name,
            link_selector=str(source.get("link_selector") or "a[href]"),
            url_include_patterns=source.get("url_include_patterns"),
        )

    raise ValueError(f"Unsupported source type: {source_type!r}")
