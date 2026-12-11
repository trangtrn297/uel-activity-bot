from __future__ import annotations

import json
import logging
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from src.models import MatchResult, PostItem

try:
    import requests  # type: ignore
except ImportError:  # pragma: no cover - fallback tested via urllib
    requests = None  # type: ignore

logger = logging.getLogger(__name__)

STRONG_DRL_KEYWORDS = frozenset(
    {
        "điểm rèn luyện",
        "đrl",
        "cộng điểm",
        "cộng đrl",
    }
)


def normalize_text(text: str) -> str:
    """Normalize Vietnamese/Unicode text to NFC, lowercase, and collapsed whitespace."""
    if not text:
        return ""
    nfc = unicodedata.normalize("NFC", text)
    return " ".join(nfc.lower().split())


def _match_keyword(normalized_text: str, keyword: str) -> bool:
    """Match a keyword phrase using Unicode-safe boundaries with punctuation fallback."""
    norm_kw = normalize_text(keyword)
    if not norm_kw or not normalized_text:
        return False

    escaped = re.escape(norm_kw)
    pattern = r"(?<!\w)" + escaped + r"(?!\w)"
    if re.search(pattern, normalized_text) is not None:
        return True

    # Fallback for keywords ending with punctuation (e.g. "đrl+", "minigame!")
    if not re.search(r"\w$", norm_kw):
        fallback_pattern = (r"(?<!\w)" if re.match(r"^\w", norm_kw) else "") + escaped
        return re.search(fallback_pattern, normalized_text) is not None

    return False


def _collect_matches(normalized_text: str, keywords: list[str]) -> list[str]:
    """Return deduplicated matched keywords preserving input order."""
    matched: list[str] = []
    seen: set[str] = set()
    for kw in keywords or []:
        norm_kw = normalize_text(kw)
        if not norm_kw or norm_kw in seen:
            continue
        if _match_keyword(normalized_text, norm_kw):
            seen.add(norm_kw)
            matched.append(kw.strip())
    return matched


def _build_excerpt(post: PostItem, max_len: int = 350) -> str:
    """Build a clean Vietnamese excerpt capped at max_len characters."""
    title = " ".join(unicodedata.normalize("NFC", post.title or "").split())
    content = " ".join(unicodedata.normalize("NFC", post.content or "").split())

    if content and title:
        if normalize_text(content).startswith(normalize_text(title)):
            raw = content
        else:
            raw = f"{title} — {content}"
    else:
        raw = content or title

    if len(raw) <= max_len:
        return raw
    return raw[: max_len - 3].rstrip() + "..."


def _mask_secret(text: str, secret: str) -> str:
    """Redact API key occurrences from error messages and logs."""
    if not secret:
        return text
    return text.replace(secret, "***")


def _strip_json_fences(raw_text: str) -> str:
    """Remove optional Markdown code fences around JSON output."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _call_gemini(
    post: PostItem,
    base_result: MatchResult,
    gemini_api_key: str,
    gemini_model: str,
    timeout: int,
) -> Optional[MatchResult]:
    """Verify and summarize a candidate post using the Gemini REST API."""
    prompt = (
        "Bạn là trợ lý lọc tin hoạt động sinh viên Trường Đại học Kinh tế - Luật (UEL).\n"
        "Hãy phân tích bài đăng sau và xác định xem bài đăng có phải là:\n"
        "1. 'minigame': minigame, giveaway, quay số trúng thưởng, đố vui có quà.\n"
        "2. 'drl': hoạt động/sự kiện/workshop/cuộc thi có cộng điểm rèn luyện (ĐRL) cho sinh viên.\n\n"
        "Trả về DUY NHẤT một JSON hợp lệ với cấu trúc:\n"
        '{"matched": true/false, "categories": ["minigame"|"drl"], '
        '"summary": "tóm tắt ngắn gọn tiếng Việt dưới 300 ký tự", '
        '"reason": "lý do ngắn gọn"}\n\n'
        f"Nguồn: {post.source_name}\n"
        f"Tiêu đề: {post.title}\n"
        f"Nội dung: {post.content[:2500]}\n"
        f"Từ khóa khớp: {', '.join(base_result.matched_keywords)}"
    )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(gemini_model, safe='')}:generateContent"
        f"?key={urllib.parse.quote(gemini_api_key, safe='')}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    try:
        if requests is not None:
            resp = requests.post(url, json=payload, timeout=timeout)
            if resp.status_code >= 400:
                raise RuntimeError(f"Gemini HTTP {resp.status_code}")
            data = resp.json()
        else:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) >= 400:
                    raise RuntimeError(f"Gemini HTTP {resp.status}")
                data = json.loads(resp.read().decode("utf-8"))

        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(_strip_json_fences(text_out))
        if not isinstance(parsed, dict):
            raise ValueError("Gemini response JSON is not an object")

        ai_matched = bool(parsed.get("matched", base_result.matched))
        raw_cats = parsed.get("categories", base_result.categories)
        valid_cats: list[str] = []
        if isinstance(raw_cats, list):
            for cat in raw_cats:
                norm_cat = normalize_text(str(cat))
                if norm_cat in {"minigame", "drl"} and norm_cat not in valid_cats:
                    valid_cats.append(norm_cat)

        if ai_matched and not valid_cats:
            valid_cats = list(base_result.categories)
        if not ai_matched:
            valid_cats = []

        ai_summary = " ".join(str(parsed.get("summary") or "").split())
        if not ai_summary:
            ai_summary = base_result.summary
        elif len(ai_summary) > 350:
            ai_summary = ai_summary[:347].rstrip() + "..."

        ai_reason = " ".join(str(parsed.get("reason") or "").split()) or base_result.reason

        return MatchResult(
            matched=ai_matched and len(valid_cats) > 0,
            categories=valid_cats,
            matched_keywords=list(base_result.matched_keywords),
            score=base_result.score if ai_matched else 0,
            summary=ai_summary,
            reason=ai_reason,
            used_ai=True,
        )
    except Exception as exc:
        safe_err = _mask_secret(str(exc), gemini_api_key)
        logger.warning("Gemini classification failed (%s); falling back to keyword result.", safe_err)
        return None


def classify_post(
    post: PostItem,
    keywords_cfg: dict,
    gemini_api_key: Optional[str] = None,
    use_gemini: bool = False,
    gemini_model: str = "gemini-2.5-flash",
    timeout: int = 20,
) -> MatchResult:
    """Classify a post for UEL minigames and DRL activities using keywords and optional Gemini."""
    norm_text = normalize_text(f"{post.title or ''}\n{post.content or ''}")

    matched_minigame = _collect_matches(norm_text, keywords_cfg.get("minigame", []))
    matched_drl = _collect_matches(norm_text, keywords_cfg.get("drl", []))
    matched_exclude = _collect_matches(norm_text, keywords_cfg.get("exclude", []))

    categories: list[str] = []
    if matched_minigame:
        categories.append("minigame")
    if matched_drl:
        categories.append("drl")

    matched_keywords: list[str] = []
    seen_kw: set[str] = set()
    for kw in matched_minigame + matched_drl:
        norm_kw = normalize_text(kw)
        if norm_kw not in seen_kw:
            seen_kw.add(norm_kw)
            matched_keywords.append(kw)

    has_explicit_minigame = len(matched_minigame) > 0
    has_strong_drl = any(
        normalize_text(kw) in STRONG_DRL_KEYWORDS for kw in matched_drl
    ) or any(_match_keyword(norm_text, term) for term in STRONG_DRL_KEYWORDS)

    excluded = (
        len(matched_exclude) > 0
        and not has_explicit_minigame
        and not has_strong_drl
    )

    matched = len(categories) > 0 and not excluded
    summary = _build_excerpt(post, max_len=350)

    if excluded:
        score = 0
        reason = f"Excluded by keyword(s): {', '.join(matched_exclude)}"
        categories = []
    elif matched:
        score = (
            len(matched_keywords)
            + (2 if has_explicit_minigame else 0)
            + (2 if has_strong_drl else 0)
        )
        reason = f"Matched {', '.join(categories)} keyword(s): {', '.join(matched_keywords)}"
    else:
        score = 0
        reason = "No matching minigame or DRL keywords"

    base_result = MatchResult(
        matched=matched,
        categories=categories,
        matched_keywords=matched_keywords,
        score=score,
        summary=summary,
        reason=reason,
        used_ai=False,
    )

    if use_gemini and gemini_api_key and gemini_api_key.strip() and base_result.matched:
        ai_result = _call_gemini(
            post=post,
            base_result=base_result,
            gemini_api_key=gemini_api_key.strip(),
            gemini_model=gemini_model,
            timeout=timeout,
        )
        if ai_result is not None:
            return ai_result

    return base_result
