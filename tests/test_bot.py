import json
import tempfile
import unicodedata
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.facebook_publisher import FacebookPagePublisher, format_facebook_post
from src.fetchers import fetch_source, parse_html_links, parse_rss_xml
from src.main import run_bot
from src.matcher import classify_post, normalize_text
from src.models import MatchResult, PostItem, canonicalize_url, make_post_id
from src.state import StateStore


DEFAULT_KEYWORDS = {
    "minigame": [
        "minigame",
        "mini game",
        "giveaway",
        "tặng quà",
        "bốc thăm",
        "vòng quay may mắn",
        "đoán đúng",
        "trúng thưởng",
        "săn quà",
        "rinh quà",
        "quà tặng",
    ],
    "drl": [
        "điểm rèn luyện",
        "đrl",
        "cộng điểm",
        "cộng đrl",
        "tích lũy điểm",
        "minh chứng điểm rèn luyện",
        "ghi nhận điểm rèn luyện",
        "appyouth",
        "tuổi trẻ uel",
        "link điểm danh",
        "cộng 5 điểm",
        "cộng 3 điểm",
    ],
    "exclude": [
        "tuyển dụng",
        "việc làm",
        "thực tập",
        "bán hàng",
        "thanh lý",
        "pass đồ",
    ],
}


def _make_post_item(
    source_id: str = "uel_test_rss",
    source_name: str = "Test UEL RSS",
    title: str = "Minigame tặng quà UEL",
    content: str = "Tham gia cộng điểm rèn luyện và nhận quà.",
    url: str = "https://www.uel.edu.vn/posts/1",
    published_at: datetime | None = None,
) -> PostItem:
    canon = canonicalize_url(url)
    return PostItem(
        id=make_post_id(source_id, None, canon, title),
        source_id=source_id,
        source_name=source_name,
        title=title,
        content=content,
        url=canon,
        published_at=published_at,
    )


class TestModels(unittest.TestCase):
    def test_canonicalize_url_strips_tracking_fragments_and_trailing_slash(self):
        raw = (
            "https://www.uel.edu.vn/tin-tuc/su-kien/"
            "?fbclid=IwAR123&utm_source=fb&utm_medium=social&utm_campaign=tet"
            "&mibextid=Zxz2cZ&ref=share&id=42#top"
        )
        cleaned = canonicalize_url(raw)
        self.assertEqual(cleaned, "https://www.uel.edu.vn/tin-tuc/su-kien?id=42")

    def test_canonicalize_url_keeps_root_or_normal_path(self):
        raw = "https://www.facebook.com/uel.edu.vn/posts/12345/?utm_term=abc#comments"
        cleaned = canonicalize_url(raw)
        self.assertEqual(cleaned, "https://www.facebook.com/uel.edu.vn/posts/12345")
        self.assertEqual(canonicalize_url("https://www.uel.edu.vn/"), "https://www.uel.edu.vn/")

    def test_make_post_id_is_deterministic(self):
        url1 = "https://www.uel.edu.vn/bai-viet/123/?fbclid=abc"
        url2 = "https://www.uel.edu.vn/bai-viet/123?utm_source=zalo#body"
        url3 = "https://www.uel.edu.vn/bai-viet/456"

        id1 = make_post_id("uel_main", None, url1, "Title A")
        id2 = make_post_id("uel_main", None, url2, "Title B")
        id3 = make_post_id("uel_main", None, url3, "Title A")

        self.assertEqual(id1, id2)
        self.assertNotEqual(id1, id3)
        self.assertEqual(len(id1), 16)


class TestStateStore(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "seen_posts.json"
        self.state_path.write_text(
            json.dumps({"seen_posts": {}, "source_last_poll": {}}, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_seen_unseen_and_save_dirty_tracking(self):
        store = StateStore(self.state_path)
        self.assertFalse(store.save())  # No changes yet

        post = _make_post_item(url="https://uel.edu.vn/1", title="Test 1")
        now = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
        self.assertFalse(store.is_seen(post.id))
        store.mark_seen(post, now)
        self.assertTrue(store.is_seen(post.id))

        self.assertTrue(store.save())   # First save after mutation
        self.assertFalse(store.save())  # Unchanged after save

        reloaded = StateStore(self.state_path)
        self.assertTrue(reloaded.is_seen(post.id))

    def test_should_poll_and_mark_polled_interval_rules(self):
        store = StateStore(self.state_path)
        now = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)

        # Interval <= 15 always returns True and mark_polled does not dirty state
        self.assertTrue(store.should_poll("rss_fast", 10, now=now))
        store.mark_polled("rss_fast", 10, now=now)
        self.assertFalse(store.save())
        self.assertTrue(store.should_poll("rss_fast", 10, now=now + timedelta(minutes=1)))
        self.assertTrue(store.should_poll("rss_15", 15, now=now))
        store.mark_polled("rss_15", 15, now=now)
        self.assertFalse(store.save())

        # Interval > 15 respects cooldown and dirties state
        self.assertTrue(store.should_poll("apify_slow", 120, now=now))
        store.mark_polled("apify_slow", 120, now=now)
        self.assertTrue(store.save())
        self.assertFalse(store.should_poll("apify_slow", 120, now=now + timedelta(minutes=60)))
        self.assertTrue(store.should_poll("apify_slow", 120, now=now + timedelta(minutes=121)))

    def test_prune_retention_and_max_items(self):
        store = StateStore(self.state_path)
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)

        old_post = _make_post_item(url="https://uel.edu.vn/old", title="Old")
        store.mark_seen(old_post, now - timedelta(days=70))
        recent_posts = []
        for i in range(5):
            p = _make_post_item(url=f"https://uel.edu.vn/recent/{i}", title=f"Recent {i}")
            recent_posts.append(p)
            store.mark_seen(p, now - timedelta(hours=5 - i))

        store.prune(max_items=3, retention_days=60, now=now)
        self.assertFalse(store.is_seen(old_post.id))
        remaining = [p for p in recent_posts if store.is_seen(p.id)]
        self.assertEqual(len(remaining), 3)
        self.assertTrue(store.is_seen(recent_posts[4].id))


class TestFetchers(unittest.TestCase):
    def test_parse_rss_xml_rss2(self):
        rss_xml = """<?xml version="1.0" encoding="UTF-8" ?>
        <rss version="2.0">
          <channel>
            <title>UEL News</title>
            <item>
              <title>Minigame chào tân sinh viên UEL</title>
              <link>https://www.facebook.com/uel.edu.vn/posts/111?fbclid=xyz</link>
              <description>Tham gia ngay để nhận quà tặng hấp dẫn!</description>
              <pubDate>Fri, 01 May 2026 08:00:00 +0700</pubDate>
            </item>
          </channel>
        </rss>"""
        posts = parse_rss_xml(rss_xml, source_id="uel_main_rss", source_name="Fanpage UEL")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].title, "Minigame chào tân sinh viên UEL")
        self.assertEqual(posts[0].url, "https://www.facebook.com/uel.edu.vn/posts/111")
        self.assertIn("quà tặng", posts[0].content)
        self.assertIsNotNone(posts[0].published_at)

    def test_parse_rss_xml_atom(self):
        atom_xml = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Tuổi trẻ UEL</title>
          <entry>
            <title>Đăng ký hoạt động cộng điểm rèn luyện</title>
            <link href="https://appyouth.uel.edu.vn/hoatdong/222" />
            <id>urn:uuid:222</id>
            <updated>2026-05-01T03:00:00Z</updated>
            <summary>Ghi nhận điểm rèn luyện học kỳ II.</summary>
          </entry>
        </feed>"""
        posts = parse_rss_xml(atom_xml, source_id="uel_youth_rss", source_name="Tuổi trẻ UEL")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].url, "https://appyouth.uel.edu.vn/hoatdong/222")
        self.assertIn("điểm rèn luyện", posts[0].title.lower())
        self.assertIsNotNone(posts[0].published_at)

    def test_parse_html_links_filters_and_resolves_relative_urls(self):
        html = """
        <html><body>
          <a href="/tin-tuc">Ngắn</a>
          <a href="/hoatdong/hoi-thao-cong-5-diem-ren-luyen">Hội thảo kỹ năng cộng 5 điểm rèn luyện UEL</a>
          <a href="https://external.example.com/spam">Liên kết ngoài không thuộc domain trường UEL</a>
          <a href="https://www.uel.edu.vn/su-kien/minigame-tang-qua/">Minigame tặng quà cho sinh viên UEL</a>
        </body></html>
        """
        posts = parse_html_links(
            html,
            base_url="https://www.uel.edu.vn/",
            source_id="uel_website_html",
            source_name="Website UEL",
            url_include_patterns=["uel.edu.vn"],
        )
        urls = [p.url for p in posts]
        self.assertIn("https://www.uel.edu.vn/hoatdong/hoi-thao-cong-5-diem-ren-luyen", urls)
        self.assertIn("https://www.uel.edu.vn/su-kien/minigame-tang-qua", urls)
        self.assertNotIn("https://external.example.com/spam", urls)
        self.assertNotIn("https://www.uel.edu.vn/tin-tuc", urls)

    @patch("src.fetchers._http_get")
    def test_fetch_source_rss_dispatches_http(self, mock_http_get):
        mock_http_get.return_value = """<rss version="2.0"><channel>
          <item><title>Minigame UEL 2026</title><link>https://uel.edu.vn/mg1</link></item>
        </channel></rss>"""

        src_cfg = {
            "id": "uel_main_rss",
            "name": "UEL RSS",
            "type": "rss",
            "url": "https://rss.app/feeds/test.xml",
            "enabled": True,
        }
        posts = fetch_source(src_cfg)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].title, "Minigame UEL 2026")
        mock_http_get.assert_called_once()

    @patch("src.fetchers._http_post_json")
    def test_fetch_source_apify_multipage_and_timeout(self, mock_post_json):
        mock_post_json.return_value = [
            {
                "postId": "98765",
                "facebookUrl": "https://www.facebook.com/hsvkinhteluat/posts/98765/?fbclid=abc",
                "pageName": "Hội Sinh viên UEL",
                "text": "Tham gia minigame nhận quà và cộng điểm rèn luyện nhé!",
                "time": "2026-05-01T08:00:00.000Z",
            }
        ]
        src_cfg = {
            "id": "uel_apify_fb",
            "name": "Fanpage UEL & Hội Sinh viên UEL (Apify)",
            "type": "apify_facebook",
            "page_urls": [
                "https://www.facebook.com/uel.edu.vn",
                "https://www.facebook.com/hsvkinhteluat",
            ],
            "results_limit": 5,
            "timeout": 180,
            "enabled": True,
        }
        posts = fetch_source(src_cfg, apify_token="apify_secret", timeout=20)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].source_name, "Hội Sinh viên UEL")
        self.assertEqual(posts[0].url, "https://www.facebook.com/hsvkinhteluat/posts/98765")
        _, kwargs = mock_post_json.call_args
        self.assertEqual(kwargs["timeout"], 180)
        self.assertEqual(
            kwargs["payload"]["startUrls"],
            [
                {"url": "https://www.facebook.com/uel.edu.vn"},
                {"url": "https://www.facebook.com/hsvkinhteluat"},
            ],
        )


class TestMatcher(unittest.TestCase):
    def test_normalize_text_vietnamese_unicode(self):
        decomposed = unicodedata.normalize("NFD", "Cộng Điểm Rèn Luyện  UEL")
        normalized = normalize_text(decomposed)
        self.assertEqual(normalized, "cộng điểm rèn luyện uel")

    def test_classify_minigame_match(self):
        post = _make_post_item(
            source_id="s1",
            source_name="UEL",
            title="Minigame tháng 5 - Rinh quà cực chất",
            content="Bình luận để tham gia bốc thăm trúng thưởng.",
            url="https://uel.edu.vn/1",
        )
        res = classify_post(post, DEFAULT_KEYWORDS)
        self.assertTrue(res.matched)
        self.assertIn("minigame", res.categories)

    def test_classify_drl_match(self):
        post = _make_post_item(
            source_id="s1",
            source_name="Tuổi trẻ UEL",
            title="Chương trình tọa đàm sinh viên",
            content="Sinh viên tham dự sẽ được cộng 5 điểm vào mục điểm rèn luyện trên AppYouth.",
            url="https://appyouth.uel.edu.vn/2",
        )
        res = classify_post(post, DEFAULT_KEYWORDS)
        self.assertTrue(res.matched)
        self.assertIn("drl", res.categories)

    def test_classify_combined_match(self):
        post = _make_post_item(
            source_id="s1",
            source_name="UEL",
            title="Mini game tuần lễ sinh viên: Tặng quà & Cộng ĐRL",
            content="Vừa có giveaway vừa ghi nhận điểm rèn luyện.",
            url="https://uel.edu.vn/3",
        )
        res = classify_post(post, DEFAULT_KEYWORDS)
        self.assertTrue(res.matched)
        self.assertIn("minigame", res.categories)
        self.assertIn("drl", res.categories)

    def test_classify_exclude_and_override(self):
        excluded_post = _make_post_item(
            source_id="s1",
            source_name="UEL",
            title="Tuyển dụng thực tập sinh tài chính",
            content="Cơ hội việc làm hấp dẫn.",
            url="https://uel.edu.vn/4",
        )
        self.assertFalse(classify_post(excluded_post, DEFAULT_KEYWORDS).matched)

        override_post = _make_post_item(
            source_id="s1",
            source_name="UEL",
            title="Ngày hội việc làm UEL - Tham gia minigame tặng quà & cộng điểm rèn luyện",
            content="Đăng ký qua AppYouth.",
            url="https://uel.edu.vn/5",
        )
        res = classify_post(override_post, DEFAULT_KEYWORDS)
        self.assertTrue(res.matched)
        self.assertIn("minigame", res.categories)
        self.assertIn("drl", res.categories)


class TestFacebookPublisher(unittest.TestCase):
    def test_format_facebook_post_contains_badges_vn_time_url_summary(self):
        pub_dt = datetime(2026, 5, 1, 1, 30, tzinfo=timezone.utc)
        post = _make_post_item(
            source_id="uel_main_rss",
            source_name="Fanpage UEL",
            title="Minigame chào hè UEL",
            content="Tham gia để nhận quà tặng và cộng điểm rèn luyện.",
            url="https://www.facebook.com/uel.edu.vn/posts/999",
            published_at=pub_dt,
        )
        match = MatchResult(
            matched=True,
            categories=["minigame", "drl"],
            matched_keywords=["minigame", "điểm rèn luyện"],
            score=4,
            summary="Tham gia để nhận quà tặng và cộng điểm rèn luyện.",
            reason="Matched minigame + drl",
        )
        text = format_facebook_post(post, match, tz_name="Asia/Ho_Chi_Minh")
        self.assertIn("MINIGAME", text.upper())
        self.assertIn("ĐRL", text.upper())
        self.assertIn("UTC+7", text)
        self.assertIn("https://www.facebook.com/uel.edu.vn/posts/999", text)
        self.assertIn("Minigame chào hè UEL", text)

    def test_publisher_dry_run_makes_no_http_call(self):
        publisher = FacebookPagePublisher(
            page_id="123456",
            page_access_token="SECRET_TOKEN_ABC",
        )
        with patch.object(publisher, "_post_once") as mock_post:
            result = publisher.publish_post("Hello UEL", link="https://uel.edu.vn/1", dry_run=True)
            mock_post.assert_not_called()
        self.assertEqual(result, {"dry_run": True, "id": "dry_run"})

    @patch("src.facebook_publisher.time.sleep", return_value=None)
    def test_publisher_success_and_retry_on_500(self, _mock_sleep):
        publisher = FacebookPagePublisher(
            page_id="123456",
            page_access_token="SECRET_TOKEN_ABC",
        )
        with patch.object(
            publisher,
            "_post_once",
            side_effect=[(500, {"error": "Internal Server Error"}), (200, {"id": "123456_789"})],
        ) as mock_post:
            resp = publisher.publish_post("Test post", link="https://uel.edu.vn/1")
            self.assertEqual(resp["id"], "123456_789")
            self.assertEqual(mock_post.call_count, 2)

    @patch("src.facebook_publisher.time.sleep", return_value=None)
    def test_publisher_masks_token_in_error(self, _mock_sleep):
        secret = "SUPER_SECRET_FB_TOKEN_999"
        publisher = FacebookPagePublisher(
            page_id="123456",
            page_access_token=secret,
        )
        with patch.object(
            publisher,
            "_post_once",
            return_value=(400, {"error": f"Invalid access_token={secret}"}),
        ):
            with self.assertRaises(Exception) as ctx:
                publisher.publish_post("Test post", link="https://uel.edu.vn/1")
            self.assertNotIn(secret, str(ctx.exception))


class TestRunBotEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.json"
        self.state_path = self.root / "seen_posts.json"
        self.state_path.write_text(
            json.dumps({"seen_posts": {}, "source_last_poll": {}}, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        config = {
            "timezone": "Asia/Ho_Chi_Minh",
            "graph_api_version": "v22.0",
            "max_post_age_hours": 48,
            "max_posts_per_run": 5,
            "state_retention_days": 60,
            "state_max_items": 1000,
            "gemini": {"enabled": False, "model": "gemini-2.5-flash"},
            "keywords": DEFAULT_KEYWORDS,
            "sources": [
                {
                    "id": "uel_test_rss",
                    "name": "Test UEL RSS",
                    "type": "rss",
                    "url": "https://rss.app/feeds/test.xml",
                    "min_interval_minutes": 10,
                    "enabled": True,
                }
            ],
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _make_post(self, idx: int, age_hours: int = 1, title: str = "Minigame tặng quà UEL") -> PostItem:
        return _make_post_item(
            source_id="uel_test_rss",
            source_name="Test UEL RSS",
            title=f"{title} #{idx}",
            content="Tham gia cộng điểm rèn luyện và nhận quà.",
            url=f"https://www.uel.edu.vn/posts/{idx}",
            published_at=datetime.now(timezone.utc) - timedelta(hours=age_hours),
        )

    def test_bootstrap_saves_state_without_publishing(self):
        posts = [self._make_post(1), self._make_post(2)]
        mock_pub = MagicMock()

        stats = run_bot(
            config_path=str(self.config_path),
            state_path=str(self.state_path),
            dry_run=False,
            bootstrap=True,
            fetcher=lambda _src, **_kw: posts,
            publisher=mock_pub,
        )

        mock_pub.publish_post.assert_not_called()
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["seen_posts"]), 2)
        self.assertTrue(stats["state_saved"])

    def test_dry_run_does_not_save_state(self):
        posts = [self._make_post(10)]
        mock_pub = MagicMock()

        stats = run_bot(
            config_path=str(self.config_path),
            state_path=str(self.state_path),
            dry_run=True,
            bootstrap=False,
            fetcher=lambda _src, **_kw: posts,
            publisher=mock_pub,
        )

        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["seen_posts"]), 0)
        self.assertFalse(stats["state_saved"])
        mock_pub.publish_post.assert_called_once()
        _, kwargs = mock_pub.publish_post.call_args
        self.assertTrue(kwargs.get("dry_run", False))

    def test_skips_old_posts_and_caps_max_posts_per_run(self):
        old_post = self._make_post(99, age_hours=72)
        fresh_posts = [self._make_post(i, age_hours=1) for i in range(1, 8)]
        mock_pub = MagicMock()
        mock_pub.publish_post.return_value = {"id": "fb_post_id"}

        stats = run_bot(
            config_path=str(self.config_path),
            state_path=str(self.state_path),
            dry_run=False,
            bootstrap=False,
            fetcher=lambda _src, **_kw: [old_post] + fresh_posts,
            publisher=mock_pub,
        )

        self.assertEqual(mock_pub.publish_post.call_count, 5)
        self.assertEqual(stats["skipped_old"], 1)
        self.assertEqual(stats["published"], 5)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        # Old post is marked seen silently to avoid re-scanning, while the 5 published posts are seen
        # and the 2 deferred posts (> max_posts_per_run) remain unseen for the next run
        self.assertIn(old_post.id, saved["seen_posts"])
        self.assertNotIn(fresh_posts[5].id, saved["seen_posts"])
        self.assertNotIn(fresh_posts[6].id, saved["seen_posts"])

    def test_publish_failure_leaves_post_unseen_for_retry(self):
        p1 = self._make_post(1)
        p2 = self._make_post(2)
        mock_pub = MagicMock()
        mock_pub.publish_post.side_effect = [
            RuntimeError("Graph API temporary failure"),
            {"id": "fb_ok_2"},
        ]

        stats = run_bot(
            config_path=str(self.config_path),
            state_path=str(self.state_path),
            dry_run=False,
            bootstrap=False,
            fetcher=lambda _src, **_kw: [p1, p2],
            publisher=mock_pub,
        )

        self.assertEqual(stats["errors"], 1)
        self.assertEqual(stats["published"], 1)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertNotIn(p1.id, saved["seen_posts"])
        self.assertIn(p2.id, saved["seen_posts"])


if __name__ == "__main__":
    unittest.main()
