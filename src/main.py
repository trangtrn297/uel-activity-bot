from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from src.deadline import check_post_deadline, resolve_vn_tz
from src.facebook_publisher import FacebookPagePublisher, format_facebook_post
from src.fetchers import fetch_source
from src.matcher import classify_post
from src.models import PostItem
from src.state import StateStore

logger = logging.getLogger(__name__)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_within_active_hours(source: dict, now: datetime, tz_name: str) -> bool:
    """Return True if now (in tz_name) falls within source['active_hours'] window."""
    active_hours = source.get("active_hours")
    if not isinstance(active_hours, dict):
        return True
    try:
        start = int(active_hours.get("start", 0)) % 24
        end = int(active_hours.get("end", 24))
    except (TypeError, ValueError):
        return True

    tz = resolve_vn_tz(tz_name)
    hour_vn = _to_utc(now).astimezone(tz).hour
    if end == 24:
        return hour_vn >= start
    end = end % 24
    if start == end:
        return True
    if start < end:
        return start <= hour_vn < end
    return hour_vn >= start or hour_vn < end


def _mask_secret(text: str, *secrets: Optional[str]) -> str:
    masked = text
    for secret in secrets:
        if secret:
            masked = masked.replace(secret, "***")
    return masked


def _invoke_fetcher(
    fetcher: Callable[..., list[PostItem]],
    source: dict,
    apify_token: Optional[str],
    timeout: int,
) -> list[PostItem]:
    sig = inspect.signature(fetcher)
    params = sig.parameters
    accepts_kwargs = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, object] = {}
    if accepts_kwargs or "apify_token" in params:
        kwargs["apify_token"] = apify_token
    if accepts_kwargs or "timeout" in params:
        kwargs["timeout"] = timeout
    return fetcher(source, **kwargs)


def run_bot(
    config_path: str,
    state_path: str,
    dry_run: bool = False,
    bootstrap: bool = False,
    now: Optional[datetime] = None,
    fetcher=fetch_source,
    publisher: Optional[FacebookPagePublisher] = None,
) -> dict:
    """Run one polling, classification, and Facebook publishing cycle."""
    with open(config_path, "r", encoding="utf-8") as fh:
        config = json.load(fh)

    state = StateStore(state_path)

    fb_page_id = os.getenv("FB_PAGE_ID", "").strip()
    fb_page_token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    apify_token = os.getenv("APIFY_TOKEN", "").strip() or None
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip() or None

    now = _to_utc(now) if now is not None else datetime.now(timezone.utc)

    bot_cfg = config.get("bot", {})
    fb_cfg = config.get("facebook", {})
    gemini_cfg = config.get("gemini", {})
    state_cfg = config.get("state", {})
    keywords_cfg = config.get("keywords", {})
    sources = config.get("sources", [])

    default_min_interval = int(
        bot_cfg.get(
            "default_poll_interval_minutes",
            config.get("default_poll_interval_minutes", 30),
        )
    )
    max_post_age_hours = float(
        bot_cfg.get("max_post_age_hours", config.get("max_post_age_hours", 72))
    )
    max_posts_per_run = int(
        bot_cfg.get("max_posts_per_run", config.get("max_posts_per_run", 10))
    )
    tz_name = str(
        bot_cfg.get("timezone", config.get("timezone", "Asia/Ho_Chi_Minh"))
    )
    timeout = int(
        bot_cfg.get("request_timeout", config.get("request_timeout", 20))
    )
    graph_version = str(
        fb_cfg.get(
            "graph_version",
            fb_cfg.get(
                "graph_api_version",
                config.get("graph_version", config.get("graph_api_version", "v22.0")),
            ),
        )
    )
    use_gemini = bool(
        gemini_cfg.get("enabled", gemini_cfg.get("use_gemini", config.get("use_gemini", False)))
    )
    gemini_model = str(
        gemini_cfg.get("model", config.get("gemini_model", "gemini-2.5-flash"))
    )
    max_items = int(
        state_cfg.get("max_items", config.get("state_max_items", 2000))
    )
    retention_days = int(
        state_cfg.get("retention_days", config.get("state_retention_days", 30))
    )

    stats = {
        "sources_polled": 0,
        "posts_fetched": 0,
        "matched": 0,
        "published": 0,
        "skipped_old": 0,
        "skipped_expired": 0,
        "errors": 0,
        "state_saved": False,
    }

    fetched_posts: list[PostItem] = []

    for source in sources:
        if not source.get("enabled", True):
            continue

        source_id = str(source.get("id") or source.get("name") or "unknown")
        min_interval = int(
            source.get(
                "poll_interval_minutes",
                source.get("min_interval_minutes", default_min_interval),
            )
        )

        if not _is_within_active_hours(source, now, tz_name):
            logger.debug("Skipping source %s (outside active_hours)", source_id)
            continue

        if not state.should_poll(source_id, min_interval, now):
            logger.debug("Skipping source %s (cooldown active)", source_id)
            continue

        page_urls = source.get("page_urls")
        batch_size = int(source.get("batch_size") or 0)
        fetch_cfg = source
        cursor_next: Optional[int] = None
        if isinstance(page_urls, list) and batch_size > 0 and len(page_urls) > batch_size:
            cursor = state.get_cursor(source_id) % len(page_urls)
            batch = (page_urls + page_urls)[cursor : cursor + batch_size]
            fetch_cfg = {**source, "page_urls": batch}
            cursor_next = (cursor + batch_size) % len(page_urls)

        try:
            posts = _invoke_fetcher(fetcher, fetch_cfg, apify_token, timeout)
            state.mark_polled(source_id, min_interval, now)
            if cursor_next is not None and not dry_run:
                state.set_cursor(source_id, cursor_next)
            stats["sources_polled"] += 1
            stats["posts_fetched"] += len(posts)
            fetched_posts.extend(posts)
        except Exception as exc:
            stats["errors"] += 1
            safe_msg = _mask_secret(str(exc), apify_token, fb_page_token, gemini_api_key)
            logger.error("Failed to fetch source %s: %s", source_id, safe_msg)

    active_publisher = publisher

    for post in fetched_posts:
        if state.is_seen(post.id):
            continue

        if bootstrap:
            if not dry_run:
                state.mark_seen(post, now)
            continue

        is_expired, deadline_str, _ = check_post_deadline(
            post, now=now, tz_name=tz_name
        )
        if is_expired:
            stats["skipped_expired"] += 1
            if not dry_run:
                state.mark_seen(post, now)
            continue

        if post.published_at is not None:
            post_dt = _to_utc(post.published_at)
            effective_max_age = (
                max(max_post_age_hours, 14 * 24) if deadline_str else max_post_age_hours
            )
            if (now - post_dt) > timedelta(hours=effective_max_age):
                stats["skipped_old"] += 1
                if not dry_run:
                    state.mark_seen(post, now)
                continue

        match = classify_post(
            post=post,
            keywords_cfg=keywords_cfg,
            gemini_api_key=gemini_api_key,
            use_gemini=use_gemini,
            gemini_model=gemini_model,
            timeout=timeout,
            now=now,
            tz_name=tz_name,
        )

        if not match.matched:
            if not dry_run:
                state.mark_seen(post, now)
            continue

        stats["matched"] += 1

        if stats["published"] >= max_posts_per_run:
            logger.info(
                "Reached max_posts_per_run (%d); deferring post %s to next run",
                max_posts_per_run,
                post.id,
            )
            continue

        message = format_facebook_post(post, match, tz_name=tz_name)

        if dry_run:
            if active_publisher is not None:
                active_publisher.publish_post(message, link=post.url, dry_run=True)
            else:
                logger.info("[DRY RUN] Preview post %s:\n%s", post.id, message)
            stats["published"] += 1
            continue

        try:
            if active_publisher is None:
                if not fb_page_id or not fb_page_token:
                    raise RuntimeError(
                        "Missing FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN for live publishing"
                    )
                active_publisher = FacebookPagePublisher(
                    page_id=fb_page_id,
                    page_access_token=fb_page_token,
                    graph_version=graph_version,
                    timeout=timeout,
                )

            share_candidates = (
                post.extra_meta.get("share_candidates")
                if isinstance(post.extra_meta, dict)
                else None
            )
            if share_candidates:
                active_publisher.publish_post(
                    message,
                    link=post.url,
                    dry_run=False,
                    link_candidates=share_candidates,
                )
            else:
                active_publisher.publish_post(message, link=post.url, dry_run=False)
            state.mark_seen(post, now)
            stats["published"] += 1
        except Exception as exc:
            stats["errors"] += 1
            safe_msg = _mask_secret(str(exc), fb_page_token, apify_token, gemini_api_key)
            logger.error("Failed to publish post %s: %s", post.id, safe_msg)

    if not dry_run:
        state.prune(max_items, retention_days, now)
        stats["state_saved"] = state.save()
    else:
        stats["state_saved"] = False

    return stats


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for the UEL activity bot."""
    parser = argparse.ArgumentParser(description="UEL Minigame & DRL Activity Bot")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument(
        "--state", default="state/seen_posts.json", help="Path to seen_posts.json"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview matches without posting or saving state"
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Mark current posts as seen without publishing",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    dry_run = args.dry_run or os.getenv("DRY_RUN", "").lower() == "true"
    bootstrap = args.bootstrap or os.getenv("BOOTSTRAP", "").lower() == "true"

    if not Path(args.config).exists():
        logger.error("Config file not found: %s", args.config)
        return 1

    try:
        stats = run_bot(
            config_path=args.config,
            state_path=args.state,
            dry_run=dry_run,
            bootstrap=bootstrap,
        )
    except Exception as exc:
        logger.error("Bot execution failed: %s", exc)
        return 1

    logger.info("Run summary: %s", stats)

    if not dry_run and stats["published"] == 0 and stats["errors"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
