"""Persistent JSON state store for seen posts and source poll throttling."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Optional, Union

from .models import PostItem

_EPOCH_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _to_utc(dt: datetime) -> datetime:
    """Convert a naive or aware datetime to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_utc_iso(dt: datetime) -> str:
    """Format a datetime as a UTC ISO-8601 string."""
    return _to_utc(dt).isoformat()


def _parse_iso(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _to_utc(parsed)


class StateStore:
    """Tracks seen post IDs and per-source last poll timestamps in a JSON file."""

    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path)
        self._data: dict[str, dict[str, Any]] = {
            "seen_posts": {},
            "source_last_poll": {},
        }
        if self.path.exists():
            raw = self.path.read_text(encoding="utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    seen = loaded.get("seen_posts")
                    polls = loaded.get("source_last_poll")
                    cursors = loaded.get("source_cursors")
                    if isinstance(seen, dict):
                        self._data["seen_posts"] = seen
                    if isinstance(polls, dict):
                        self._data["source_last_poll"] = polls
                    if isinstance(cursors, dict):
                        self._data["source_cursors"] = cursors

    def is_seen(self, post_id: str) -> bool:
        """Return True if post_id has already been recorded."""
        return post_id in self._data["seen_posts"]

    def mark_seen(self, post: PostItem, now: datetime) -> None:
        """Record a post as seen with a UTC ISO-8601 first_seen_at timestamp."""
        if post.id in self._data["seen_posts"]:
            return
        self._data["seen_posts"][post.id] = {
            "first_seen_at": _to_utc_iso(now),
            "source_id": post.source_id,
            "url": post.url,
            "title": post.title,
        }

    def should_poll(self, source_id: str, min_interval_minutes: int, now: datetime) -> bool:
        """Determine whether a source should be polled at the given time."""
        if min_interval_minutes <= 15:
            return True
        last_iso = self._data["source_last_poll"].get(source_id)
        if not last_iso:
            return True
        last_dt = _parse_iso(last_iso)
        if last_dt is None:
            return True
        return (_to_utc(now) - last_dt) >= timedelta(minutes=min_interval_minutes)

    def mark_polled(self, source_id: str, min_interval_minutes: int, now: datetime) -> None:
        """Persist source_last_poll only when min_interval_minutes > 15."""
        if min_interval_minutes <= 15:
            return
        self._data["source_last_poll"][source_id] = _to_utc_iso(now)

    def get_cursor(self, source_id: str) -> int:
        """Return the round-robin batch cursor for a source (defaults to 0)."""
        cursors = self._data.get("source_cursors", {})
        try:
            return max(0, int(cursors.get(source_id, 0)))
        except (TypeError, ValueError):
            return 0

    def set_cursor(self, source_id: str, cursor: int) -> None:
        """Persist the round-robin batch cursor for a source."""
        cursors = self._data.setdefault("source_cursors", {})
        cursors[source_id] = max(0, int(cursor))

    def prune(self, max_items: int, retention_days: int, now: datetime) -> None:
        """Drop expired seen_posts entries and cap total entries to max_items."""
        seen: dict[str, dict[str, Any]] = self._data["seen_posts"]
        now_utc = _to_utc(now)

        if retention_days > 0:
            cutoff = now_utc - timedelta(days=retention_days)
            kept: dict[str, dict[str, Any]] = {}
            for post_id, entry in seen.items():
                first_seen = _parse_iso(entry.get("first_seen_at") if isinstance(entry, dict) else None)
                if first_seen is not None and first_seen >= cutoff:
                    kept[post_id] = entry
            seen = kept

        if max_items >= 0 and len(seen) > max_items:
            def _sort_key(item: tuple[str, dict[str, Any]]) -> tuple[datetime, str]:
                post_id, entry = item
                ts = _parse_iso(entry.get("first_seen_at") if isinstance(entry, dict) else None)
                return (ts if ts is not None else _EPOCH_MIN_UTC, post_id)

            most_recent = sorted(seen.items(), key=_sort_key, reverse=True)[:max_items]
            seen = dict(most_recent)

        self._data["seen_posts"] = seen

    def save(self) -> bool:
        """Write deterministic JSON to disk only if content changed or file is missing."""
        payload = json.dumps(self._data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        if self.path.exists():
            existing = self.path.read_text(encoding="utf-8")
            if existing == payload:
                return False

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(payload, encoding="utf-8")
        return True
