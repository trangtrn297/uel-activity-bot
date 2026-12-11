from __future__ import annotations

import json
import logging
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Optional

from src.deadline import resolve_vn_tz
from src.models import MatchResult, PostItem

try:
    import requests  # type: ignore
except ImportError:  # pragma: no cover - fallback tested via urllib
    requests = None  # type: ignore

logger = logging.getLogger(__name__)


def _resolve_timezone(tz_name: str):
    """Resolve timezone safely on Windows without tzdata."""
    return resolve_vn_tz(tz_name)


def _format_number(value: object) -> Optional[str]:
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    return str(int(num)) if num.is_integer() else f"{num:g}"


def _format_benefits_line(post: PostItem) -> Optional[str]:
    if not isinstance(post.extra_meta, dict):
        return None
    drl_pts = _format_number(post.extra_meta.get("drl_points"))
    drl_crit = str(post.extra_meta.get("drl_criteria") or "").strip()
    ctxh = _format_number(post.extra_meta.get("ctxh_days"))

    parts: list[str] = []
    if drl_pts:
        parts.append(f"+{drl_pts} ĐRL ({drl_crit})" if drl_crit else f"+{drl_pts} ĐRL")
    if ctxh:
        parts.append(f"+{ctxh} ngày CTXH")
    if not parts:
        return None
    return f"⭐ Quyền lợi: {', '.join(parts)}"


def _norm_compare(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text or "").lower().split())


def format_facebook_post(
    post: PostItem,
    match: MatchResult,
    tz_name: str = "Asia/Ho_Chi_Minh",
) -> str:
    """Format a matched activity post for publishing to a Facebook Page."""
    cats = set(match.categories or [])
    if "minigame" in cats and "drl" in cats:
        badge = "🔥 [MINIGAME + ĐRL UEL]"
    elif "minigame" in cats:
        badge = "🎁 [MINIGAME UEL]"
    else:
        badge = "🏅 [CỘNG ĐIỂM RÈN LUYỆN UEL]"

    title = " ".join((post.title or "").split())
    summary = " ".join((match.summary or "").split())

    lines: list[str] = [badge, f"📌 Nguồn: {post.source_name or 'UEL'}"]

    if title and summary:
        norm_title = _norm_compare(title)
        norm_summary = _norm_compare(summary)
        if norm_summary == norm_title or norm_summary.startswith(norm_title):
            lines.append("")
            lines.append(summary)
        else:
            lines.append(f"📝 {title}")
            lines.append("")
            lines.append(summary)
    elif summary:
        lines.append("")
        lines.append(summary)
    elif title:
        lines.append(f"📝 {title}")

    benefits_line = _format_benefits_line(post)
    if benefits_line or match.deadline_str:
        lines.append("")
        if benefits_line:
            lines.append(benefits_line)
        if match.deadline_str:
            lines.append(f"⏳ Hạn chót: {match.deadline_str}")

    if match.matched_keywords:
        lines.append("")
        lines.append(f"🏷️ Từ khóa: {', '.join(match.matched_keywords)}")

    if post.url:
        lines.append(f"🔗 Xem bài gốc: {post.url}")

    tz = _resolve_timezone(tz_name)
    scan_time = datetime.now(timezone.utc).astimezone(tz)
    lines.append(f"⏰ Cập nhật: {scan_time.strftime('%d/%m/%Y %H:%M')} (UTC+7)")

    return "\n".join(lines)


class FacebookPagePublisher:
    """Client for publishing posts to a Facebook Page via the Graph API."""

    def __init__(
        self,
        page_id: str,
        page_access_token: str,
        graph_version: str = "v22.0",
        timeout: int = 20,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        self.page_id = page_id
        self.page_access_token = page_access_token
        self.graph_version = graph_version
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.retry_backoff = max(0.0, retry_backoff)

    def _mask_token(self, text: str) -> str:
        if not text or not self.page_access_token:
            return text
        masked = text.replace(self.page_access_token, "***")
        encoded = urllib.parse.quote(self.page_access_token, safe="")
        if encoded and encoded != self.page_access_token:
            masked = masked.replace(encoded, "***")
        return masked

    def _post_once(self, url: str, payload: dict[str, str]) -> tuple[int, dict]:
        if requests is not None:
            resp = requests.post(url, data=payload, timeout=self.timeout)
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text}
            return resp.status_code, body

        encoded_data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=encoded_data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {"raw": raw}
                return getattr(resp, "status", 200), body
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"raw": raw}
            return err.code, body

    def publish_post(
        self,
        message: str,
        link: Optional[str] = None,
        dry_run: bool = False,
        link_candidates: Optional[list[str]] = None,
    ) -> dict:
        """Publish a post to the configured Facebook Page feed."""
        if dry_run:
            return {"dry_run": True, "id": "dry_run"}

        if not self.page_id or not self.page_access_token:
            raise RuntimeError("Missing Facebook page_id or page_access_token")

        url = f"https://graph.facebook.com/{self.graph_version}/{self.page_id}/feed"

        candidate_queue: list[str] = []
        for cand in (link_candidates or []):
            cleaned = str(cand or "").strip()
            if cleaned and cleaned not in candidate_queue:
                candidate_queue.append(cleaned)
        if link and link.strip():
            cleaned_link = link.strip()
            if cleaned_link not in candidate_queue:
                candidate_queue.append(cleaned_link)

        link_idx = 0
        fallback_message_only = False

        def _build_payload() -> dict[str, str]:
            data: dict[str, str] = {
                "message": message,
                "access_token": self.page_access_token,
            }
            if not fallback_message_only and link_idx < len(candidate_queue):
                data["link"] = candidate_queue[link_idx]
            return data

        last_error: Optional[Exception] = None

        for attempt in range(self.max_retries):
            try:
                while True:
                    payload = _build_payload()
                    status_code, body = self._post_once(url, payload)
                    if 200 <= status_code < 300:
                        if "link" in payload:
                            logger.info("Published Facebook post with link=%s", payload["link"])
                        else:
                            logger.info("Published Facebook post without link attachment (message-only fallback)")
                        return body

                    err_info = body.get("error") if isinstance(body, dict) else None
                    if (
                        status_code == 400
                        and "link" in payload
                        and isinstance(err_info, dict)
                        and err_info.get("code") == 1500
                    ):
                        rejected_link = payload["link"]
                        if link_idx + 1 < len(candidate_queue):
                            link_idx += 1
                            logger.warning(
                                "Facebook rejected link %s (code 1500); trying next share candidate %s",
                                rejected_link,
                                candidate_queue[link_idx],
                            )
                            continue
                        if not fallback_message_only:
                            fallback_message_only = True
                            logger.warning(
                                "Facebook rejected all link candidates (code 1500, last=%s); retrying without link field",
                                rejected_link,
                            )
                            continue
                    break

                err_msg = self._mask_token(
                    f"Facebook Graph API HTTP {status_code}: {body}"
                )
                is_transient = status_code == 429 or status_code >= 500
                if not is_transient:
                    raise RuntimeError(err_msg)

                last_error = RuntimeError(err_msg)
            except Exception as exc:
                safe_msg = self._mask_token(str(exc))
                if isinstance(exc, RuntimeError) and "Facebook Graph API HTTP 4" in safe_msg and "HTTP 429" not in safe_msg:
                    raise RuntimeError(safe_msg) from None
                last_error = RuntimeError(safe_msg)

            if attempt < self.max_retries - 1:
                delay = self.retry_backoff * (2**attempt)
                logger.warning(
                    "Facebook publish attempt %d/%d failed (%s); retrying in %.2fs",
                    attempt + 1,
                    self.max_retries,
                    self._mask_token(str(last_error)),
                    delay,
                )
                if delay > 0:
                    time.sleep(delay)

        raise RuntimeError(
            self._mask_token(str(last_error or "Facebook publish failed"))
        )
