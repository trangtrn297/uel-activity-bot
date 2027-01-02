"""Vietnamese deadline, event-date, and closed-post detection utilities."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
import re
from typing import Optional
import unicodedata
from zoneinfo import ZoneInfo

from .models import PostItem

_FALLBACK_VN_TZ = timezone(timedelta(hours=7))

_CLOSED_PHRASES: tuple[str, ...] = (
    "đã đóng đơn",
    "đã đóng form",
    "hết hạn đăng ký",
    "đóng link đăng ký",
    "đã kết thúc đăng ký",
    "công bố kết quả minigame",
    "kết quả minigame",
    "chúc mừng các bạn trúng",
    "[recap]",
    "recap chương trình",
    "recap hội thảo",
    "tổng kết chương trình",
    "nhìn lại hành trình",
)

_ALWAYS_OPEN_RE = re.compile(r"(?<!\d)24\s*/\s*(?:7|24)(?!\d)")
_ANNIVERSARY_RANGE_RE = re.compile(
    r"\(?\s*\b\d{1,2}[/.-]\d{1,2}[/.-](?P<year1>\d{4})\s*"
    r"(?:-|–|—|đến)\s*"
    r"\d{1,2}[/.-]\d{1,2}[/.-]\d{4}\b\s*\)?",
    flags=re.IGNORECASE,
)

_TIME_EXPR = r"(?<!\d)(?:\d{1,2}(?:[hg]\d{0,2}|:\d{2}))(?!\d)"
_DATE_EXPR = r"(?<!\d)(?:\d{1,2})[/.-](?:\d{1,2})(?:[/.-]\d{2,4})?(?!\d)(?![/.-]\d)"

_RANGE_RE = re.compile(
    r"(?P<prefix>(?:thời\s+gian\s+diễn\s+ra|diễn\s+ra\s+vào|tổ\s+chức\s+vào)\s*[:\-–—]?\s*)?"
    r"\btừ\s+(?:ngày\s+)?"
    r"(?:" + _TIME_EXPR + r"\s*(?:[,(-]?\s*(?:ngày\s+)?)?)?"
    r"(?P<start_date>" + _DATE_EXPR + r")"
    r"(?:\s*(?:\(\s*(?:lúc\s*)?|,\s*|-\s*|\s+lúc\s+|\s+)" + _TIME_EXPR + r"\)?)?"
    r"\s*(?:đến|-|–|—)\s*(?:hết\s+)?(?:ngày\s+)?"
    r"(?:(?P<end_t_before>" + _TIME_EXPR + r")\s*(?:[,(-]?\s*(?:ngày\s+)?)?)?"
    r"(?P<end_day>\d{1,2})[/.-](?P<end_month>\d{1,2})(?:[/.-](?P<end_year>\d{2,4}))?(?!\d)(?![/.-]\d)"
    r"(?:\s*(?:\(\s*(?:lúc\s*)?|,\s*|-\s*|\s+lúc\s+|\s+)(?P<end_t_after>" + _TIME_EXPR + r")\)?)?",
    flags=re.IGNORECASE,
)

_DATETIME_FRAGMENT = (
    r"(?:(?P<t_before>" + _TIME_EXPR + r")\s*(?:[,(-]?\s*(?:ngày\s+)?)?)?"
    r"(?:ngày\s+)?"
    r"(?P<day>\d{1,2})[/.-](?P<month>\d{1,2})(?:[/.-](?P<year>\d{2,4}))?(?!\d)(?![/.-]\d)"
    r"(?:\s*(?:\(\s*(?:lúc|trước|đến)?\s*|,\s*|-\s*|\s+lúc\s+|\s+)(?P<t_after>" + _TIME_EXPR + r")\)?)?"
)

_DEADLINE_CUE_RE = re.compile(
    r"(?:"
    r"hạn\s+chót|hạn\s+nộp|hạn\s+đăng\s+ký|hạn\s+cuối|deadline|"
    r"đóng\s+đơn|đóng\s+form|đóng\s+link|đến\s+hết|kéo\s+dài\s+đến|"
    r"tham\s+gia\s+đến|bình\s+luận\s+đến|trước\s+ngày|kết\s+thúc\s+vào|"
    r"trước\s+(?=" + _TIME_EXPR + r")"
    r")"
    r"(?:\s*[:\-–—,]?\s*(?:\n\s*)?[^\n.;!?]{0,40}?)"
    + _DATETIME_FRAGMENT,
    flags=re.IGNORECASE,
)

_EVENT_CUE_RE = re.compile(
    r"(?:thời\s+gian\s+diễn\s+ra|diễn\s+ra\s+vào|tổ\s+chức\s+vào|thời\s+gian\s*:)"
    r"(?:\s*[:\-–—,]?\s*(?:\n\s*)?[^\n.;!?]{0,40}?)"
    + _DATETIME_FRAGMENT,
    flags=re.IGNORECASE,
)

_TIME_PARSE_RE = re.compile(r"^(\d{1,2})\s*([hg:])\s*(\d{2})?$", flags=re.IGNORECASE)
_START_YEAR_RE = re.compile(r"^\d{1,2}[/.-]\d{1,2}[/.-](\d{2,4})$")


def resolve_vn_tz(tz_name: str = "Asia/Ho_Chi_Minh") -> tzinfo:
    """Resolve the configured timezone with a fixed UTC+7 fallback for Windows."""
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return _FALLBACK_VN_TZ


def _to_tz(dt: datetime, target_tz: tzinfo, naive_tz: tzinfo) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=naive_tz).astimezone(target_tz)
    return dt.astimezone(target_tz)


def _normalize_preserve_lines(text: str) -> str:
    """Normalize text to NFC lowercase while keeping line breaks for clause boundaries."""
    if not text:
        return ""
    nfc = unicodedata.normalize("NFC", text).lower()
    lines = [" ".join(line.split()) for line in nfc.splitlines()]
    return "\n".join(line for line in lines if line)


def _parse_time_token(token: Optional[str]) -> Optional[tuple[int, int]]:
    if not token:
        return None
    m = _TIME_PARSE_RE.match(token.strip())
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(3)) if m.group(3) is not None else 0
    if hour == 24 and minute == 0:
        return (23, 59)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return (hour, minute)


def _resolve_year(
    year_str: Optional[str],
    month: int,
    ref_dt: datetime,
    fallback_year: Optional[int] = None,
) -> int:
    if year_str:
        val = int(year_str)
        return (2000 + val) if len(year_str) == 2 else val

    base_year = fallback_year if fallback_year is not None else ref_dt.year
    if fallback_year is None:
        if ref_dt.month >= 11 and month <= 2:
            base_year += 1
        elif ref_dt.month <= 2 and month >= 11:
            base_year -= 1
    return base_year


def _build_candidate(
    day_str: str,
    month_str: str,
    year_str: Optional[str],
    t_before: Optional[str],
    t_after: Optional[str],
    ref_dt: datetime,
    tz: tzinfo,
    fallback_year: Optional[int] = None,
) -> Optional[tuple[datetime, bool]]:
    day = int(day_str)
    month = int(month_str)
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None

    year = _resolve_year(year_str, month, ref_dt, fallback_year=fallback_year)
    parsed_time = _parse_time_token(t_before) or _parse_time_token(t_after)
    has_time = parsed_time is not None
    hour, minute = parsed_time if parsed_time is not None else (0, 0)

    try:
        dt = datetime(year, month, day, hour, minute, tzinfo=tz)
    except ValueError:
        return None
    return (dt, has_time)


def _strip_noise(text: str, current_year: int) -> str:
    cleaned = _ALWAYS_OPEN_RE.sub(" ", text)

    def _replace_anniversary(match: re.Match[str]) -> str:
        if int(match.group("year1")) < current_year - 1:
            return " "
        return match.group(0)

    return _ANNIVERSARY_RANGE_RE.sub(_replace_anniversary, cleaned)


def _pick_latest(candidates: list[tuple[datetime, bool]]) -> tuple[datetime, bool]:
    return max(candidates, key=lambda item: (item[0], item[1]))


def check_post_deadline(
    post: PostItem,
    now: Optional[datetime] = None,
    tz_name: str = "Asia/Ho_Chi_Minh",
) -> tuple[bool, Optional[str], str]:
    """Evaluate whether a post has expired and format its deadline in Vietnam time."""
    tz = resolve_vn_tz(tz_name)
    now_utc = _to_tz(now, timezone.utc, timezone.utc) if now is not None else datetime.now(timezone.utc)
    now_vn = now_utc.astimezone(tz)

    # Rule 1: Upstream closed/full/ended flag
    if post.is_expired_flag:
        formatted: Optional[str] = None
        if post.deadline_at is not None:
            deadline_vn = _to_tz(post.deadline_at, tz, tz)
            fmt_str = "%H:%M %d/%m/%Y" if post.has_time_in_deadline else "%d/%m/%Y"
            formatted = deadline_vn.strftime(fmt_str)
        return (True, formatted, "Hoạt động đã kết thúc hoặc hết slot")

    # Rule 2: Structured post.deadline_at
    if post.deadline_at is not None:
        deadline_vn = _to_tz(post.deadline_at, tz, tz)
        if post.has_time_in_deadline and (
            deadline_vn.hour,
            deadline_vn.minute,
            deadline_vn.second,
        ) != (0, 0, 0):
            fmt = deadline_vn.strftime("%H:%M %d/%m/%Y")
            expired = deadline_vn < now_vn
        else:
            fmt = deadline_vn.strftime("%d/%m/%Y")
            expired = deadline_vn.date() < now_vn.date()
        return (expired, fmt, "Đã quá hạn nộp" if expired else "Còn hạn nộp")

    raw_text = f"{post.title or ''}\n{post.content or ''}"
    norm_single_line = " ".join(unicodedata.normalize("NFC", raw_text).lower().split())

    # Rule 3: Explicit closed/recap/winner phrases
    if any(phrase in norm_single_line for phrase in _CLOSED_PHRASES):
        return (True, None, "Bài tổng kết/công bố kết quả/đã đóng đơn")

    # Rule 4: Vietnamese text deadline & event-date extraction
    cleaned_text = _strip_noise(_normalize_preserve_lines(raw_text), now_vn.year)
    ref_dt = _to_tz(post.published_at, tz, timezone.utc) if post.published_at is not None else now_vn

    deadline_candidates: list[tuple[datetime, bool]] = []
    event_candidates: list[tuple[datetime, bool]] = []

    for match in _RANGE_RE.finditer(cleaned_text):
        start_year_match = _START_YEAR_RE.match(match.group("start_date") or "")
        fallback_year: Optional[int] = None
        if start_year_match and not match.group("end_year"):
            y_str = start_year_match.group(1)
            fallback_year = (2000 + int(y_str)) if len(y_str) == 2 else int(y_str)
        cand = _build_candidate(
            match.group("end_day"),
            match.group("end_month"),
            match.group("end_year"),
            match.group("end_t_before"),
            match.group("end_t_after"),
            ref_dt,
            tz,
            fallback_year=fallback_year,
        )
        if cand is not None:
            if match.group("prefix"):
                event_candidates.append(cand)
            else:
                deadline_candidates.append(cand)

    for match in _DEADLINE_CUE_RE.finditer(cleaned_text):
        cand = _build_candidate(
            match.group("day"),
            match.group("month"),
            match.group("year"),
            match.group("t_before"),
            match.group("t_after"),
            ref_dt,
            tz,
        )
        if cand is not None:
            deadline_candidates.append(cand)

    if deadline_candidates:
        dt, has_time = _pick_latest(deadline_candidates)
        if has_time and dt < now_vn:
            return (True, dt.strftime("%H:%M %d/%m/%Y"), "Đã quá hạn nộp")
        if not has_time and dt.date() < now_vn.date():
            return (True, dt.strftime("%d/%m/%Y"), "Đã quá hạn nộp")
        fmt = dt.strftime("%H:%M %d/%m/%Y" if has_time else "%d/%m/%Y")
        return (False, fmt, "Còn hạn nộp")

    for match in _EVENT_CUE_RE.finditer(cleaned_text):
        cand = _build_candidate(
            match.group("day"),
            match.group("month"),
            match.group("year"),
            match.group("t_before"),
            match.group("t_after"),
            ref_dt,
            tz,
        )
        if cand is not None:
            event_candidates.append(cand)

    if event_candidates:
        dt, has_time = _pick_latest(event_candidates)
        if dt.date() < now_vn.date():
            return (True, dt.strftime("%d/%m/%Y"), "Sự kiện đã diễn ra")
        fmt = dt.strftime("%H:%M %d/%m/%Y" if has_time else "%d/%m/%Y")
        return (False, fmt, "Sự kiện sắp diễn ra")

    return (False, None, "Không ghi hạn cụ thể")
