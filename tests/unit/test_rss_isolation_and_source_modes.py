import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scrollarr.database import (
    Base,
    Chapter,
    Source,
    Story,
    SOURCE_MODE_DISABLED,
    SOURCE_MODE_ENABLED,
    SOURCE_MODE_MONITOR_ONLY,
)
from scrollarr.job_manager import JobManager
from scrollarr.rate_limiter import rate_limiter
from scrollarr.sources.royalroad import RoyalRoadSource
from scrollarr.story_manager import StoryManager


SAMPLE_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Thresholder | Royal Road</title>
    <description>Perry steps through portals.</description>
    <item>
      <title>Thresholder - Chapter 2: Arrival</title>
      <link>https://www.royalroad.com/fiction/60396/thresholder/chapter/1002/chapter-2</link>
      <pubDate>Tue, 14 Jan 2025 12:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""


def _make_response(status=200, text="", headers=None, url="https://www.royalroad.com/fiction/syndication/60396"):
    resp = requests.Response()
    resp.status_code = status
    resp._content = text.encode("utf-8")
    resp.encoding = "utf-8"
    resp.headers.update(headers or {})
    resp.url = url
    return resp


class TestRssBucketIsolation(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
        rate_limiter.configure_source(
            "royalroad-feed",
            {"rate_limit_requests_per_minute": 1000, "rate_limit_min_interval_seconds": 0.0},
        )
        self.rr = RoyalRoadSource()
        self.rr.requester.delay_range = (0, 0)

    def tearDown(self):
        rate_limiter.reset()

    @patch("requests.Session.get")
    def test_rss_feed_succeeds_while_page_bucket_in_error_state(self, mock_get):
        # Put the main royalroad page bucket into Error State
        for _ in range(3):
            rate_limiter.record_rate_limit("royalroad", reason="anti-bot challenge")
        self.assertTrue(rate_limiter.is_in_error_state("royalroad"))
        self.assertFalse(rate_limiter.is_in_error_state("royalroad-feed"))

        mock_get.return_value = _make_response(200, SAMPLE_RSS)
        with rate_limiter.polling_context():
            feed_data = self.rr.get_feed_updates("https://www.royalroad.com/fiction/60396/thresholder")

        self.assertIsNotNone(feed_data)
        self.assertEqual(len(feed_data["chapters"]), 1)
        self.assertEqual(feed_data["chapters"][0]["title"], "Chapter 2: Arrival")
        # Page bucket remains in Error State; feed bucket stays clean
        self.assertTrue(rate_limiter.is_in_error_state("royalroad"))
        self.assertFalse(rate_limiter.is_in_error_state("royalroad-feed"))


class TestPollingAndSourceModes(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        self.engine = create_engine(f"sqlite:///{self.db_path}")
        Base.metadata.create_all(self.engine)
        self.TestSession = sessionmaker(bind=self.engine)

        self.patch_jm_session = patch("scrollarr.job_manager.SessionLocal", self.TestSession)
        self.patch_sm_session = patch("scrollarr.story_manager.SessionLocal", self.TestSession)
        self.patch_jm_session.start()
        self.patch_sm_session.start()

    def tearDown(self):
        self.patch_jm_session.stop()
        self.patch_sm_session.stop()
        rate_limiter.reset()
        self.engine.dispose()
        self.tmpdir.cleanup()

    def test_source_effective_mode(self):
        self.assertEqual(Source(name="A", key="a", is_enabled=True, mode="enabled").effective_mode, SOURCE_MODE_ENABLED)
        self.assertEqual(Source(name="B", key="b", is_enabled=True, mode="monitor_only").effective_mode, SOURCE_MODE_MONITOR_ONLY)
        self.assertEqual(Source(name="C", key="c", is_enabled=False, mode="disabled").effective_mode, SOURCE_MODE_DISABLED)
        # Legacy row with is_enabled=False and default mode still resolves to disabled
        self.assertEqual(Source(name="D", key="d", is_enabled=False, mode="enabled").effective_mode, SOURCE_MODE_DISABLED)

    @patch("scrollarr.job_manager.StoryManager")
    def test_check_for_updates_runs_feed_only_when_royalroad_in_error_state(self, MockSM):
        session = self.TestSession()
        try:
            session.add(Source(name="Royal Road", key="royalroad", is_enabled=True, mode=SOURCE_MODE_ENABLED))
            session.add(Source(name="AO3", key="ao3", is_enabled=True, mode=SOURCE_MODE_ENABLED))
            rr_story = Story(
                title="Thresholder",
                author="Alexander Wales",
                source_url="https://www.royalroad.com/fiction/60396/thresholder",
                provider_name="royalroad",
                is_monitored=True,
            )
            ao3_story = Story(
                title="AO3 Fic",
                author="Author",
                source_url="https://archiveofourown.org/works/999",
                provider_name="ao3",
                is_monitored=True,
            )
            session.add_all([rr_story, ao3_story])
            session.commit()
            rr_id = rr_story.id
        finally:
            session.close()

        # Put both royalroad and ao3 page buckets into Error State
        for key in ("royalroad", "ao3"):
            for _ in range(3):
                rate_limiter.record_rate_limit(key)
            self.assertTrue(rate_limiter.is_in_error_state(key))

        rr_provider = RoyalRoadSource()
        ao3_provider = MagicMock()
        ao3_provider.key = "ao3"
        ao3_provider.supports_feed_updates.return_value = False
        ao3_provider.feed_source_key = None

        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value
        jm.story_manager.source_manager.get_provider_by_key.side_effect = lambda k: {
            "royalroad": rr_provider,
            "ao3": ao3_provider,
        }.get(k)
        jm.story_manager.source_manager.get_provider_for_url.return_value = None

        jm.check_for_updates()

        # Royal Road still polled in feed_only mode; AO3 (no isolated feed) was skipped
        jm.story_manager.check_story_updates.assert_called_once_with(rr_id, feed_only=True)

        # If the royalroad-feed bucket itself enters Error State, polling skips it too
        jm.story_manager.check_story_updates.reset_mock()
        for _ in range(3):
            rate_limiter.record_rate_limit("royalroad-feed")
        jm.check_for_updates()
        jm.story_manager.check_story_updates.assert_not_called()

    def test_story_manager_feed_only_skips_html_fallback_when_story_has_no_chapters(self):
        sm = StoryManager()
        sm.notification_manager = MagicMock()
        rr = RoyalRoadSource()
        rr.get_metadata = MagicMock(side_effect=AssertionError("HTML metadata must not be fetched in feed_only mode"))
        rr.get_chapter_list = MagicMock(side_effect=AssertionError("HTML chapter list must not be fetched in feed_only mode"))
        sm.source_manager = MagicMock()
        sm.source_manager.get_provider_by_key.return_value = rr
        sm.source_manager.get_provider_for_url.return_value = rr

        session = self.TestSession()
        try:
            story = Story(
                title="Empty Story",
                author="Author",
                source_url="https://www.royalroad.com/fiction/60396/thresholder",
                provider_name="royalroad",
                is_monitored=True,
            )
            session.add(story)
            session.commit()
            story_id = story.id
        finally:
            session.close()

        # No existing chapters -> _try_feed_update returns None -> feed_only returns 0 without HTML calls
        with patch.object(sm.library_manager, "get_library_root", return_value=Path(self.tmpdir.name)):
            result = sm.check_story_updates(story_id, feed_only=True)
        self.assertEqual(result, 0)
        rr.get_metadata.assert_not_called()
        rr.get_chapter_list.assert_not_called()

    @patch("scrollarr.job_manager.StoryManager")
    def test_monitor_only_mode_polls_updates_but_skips_downloads(self, MockSM):
        session = self.TestSession()
        try:
            session.add_all([
                Source(name="Royal Road", key="royalroad", is_enabled=True, mode=SOURCE_MODE_MONITOR_ONLY),
                Source(name="AO3", key="ao3", is_enabled=False, mode=SOURCE_MODE_DISABLED),
                Source(name="SpaceBattles", key="spacebattles", is_enabled=True, mode=SOURCE_MODE_ENABLED),
            ])
            rr_story = Story(
                title="RR Monitored",
                author="A",
                source_url="https://www.royalroad.com/fiction/1",
                provider_name="royalroad",
                is_monitored=True,
            )
            ao3_story = Story(
                title="AO3 Disabled",
                author="B",
                source_url="https://archiveofourown.org/works/2",
                provider_name="ao3",
                is_monitored=True,
            )
            sb_story = Story(
                title="SB Enabled",
                author="C",
                source_url="https://forums.spacebattles.com/threads/3",
                provider_name="spacebattles",
                is_monitored=True,
            )
            session.add_all([rr_story, ao3_story, sb_story])
            session.flush()
            rr_chap = Chapter(
                story_id=rr_story.id,
                title="RR Ch 1",
                source_url="https://www.royalroad.com/fiction/1/chapter/10",
                index=1,
                status="pending",
            )
            sb_chap = Chapter(
                story_id=sb_story.id,
                title="SB Ch 1",
                source_url="https://forums.spacebattles.com/threads/3/post-1",
                index=1,
                status="pending",
            )
            session.add_all([rr_chap, sb_chap])
            session.commit()
            rr_story_id, sb_story_id = rr_story.id, sb_story.id
            rr_chap_id, sb_chap_id = rr_chap.id, sb_chap.id
        finally:
            session.close()

        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value
        jm.story_manager.source_manager.get_provider_by_key.return_value = None
        jm.story_manager.source_manager.get_provider_for_url.return_value = None
        rate_limiter.configure_source("royalroad", {"rate_limit_requests_per_minute": 1000, "rate_limit_min_interval_seconds": 0.0})
        rate_limiter.configure_source("spacebattles", {"rate_limit_requests_per_minute": 1000, "rate_limit_min_interval_seconds": 0.0})

        # 1. check_for_updates polls monitor_only (royalroad) and enabled (spacebattles), skips disabled (ao3)
        jm.check_for_updates()
        polled_ids = {call.args[0] for call in jm.story_manager.check_story_updates.call_args_list}
        self.assertEqual(polled_ids, {rr_story_id, sb_story_id})

        # 2. process_download_queue skips monitor_only (royalroad) chapters and downloads enabled (spacebattles)
        sb_provider = MagicMock()
        sb_provider.key = "spacebattles"
        sb_provider.get_batch_chapter_contents = None
        sb_provider.get_chapter_content.return_value = "<p>Hello</p>"
        jm.story_manager.source_manager.get_provider_by_key.side_effect = lambda k: sb_provider if k == "spacebattles" else None
        jm.story_manager.library_manager.get_chapter_absolute_path.return_value = Path(self.tmpdir.name) / "ch1.html"
        jm.story_manager._process_chapter_images.side_effect = lambda content, *args, **kwargs: content

        jm.process_download_queue()

        session = self.TestSession()
        try:
            rr_c = session.query(Chapter).filter_by(id=rr_chap_id).first()
            sb_c = session.query(Chapter).filter_by(id=sb_chap_id).first()
            # Royal Road chapter stayed pending (not downloaded, not failed)
            self.assertEqual(rr_c.status, "pending")
            # SpaceBattles chapter downloaded
            self.assertEqual(sb_c.status, "downloaded")
        finally:
            session.close()


class TestSourceModeApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "api.db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.TestSession = sessionmaker(bind=self.engine)

        session = self.TestSession()
        try:
            session.add(Source(name="Royal Road", key="royalroad", is_enabled=True, mode=SOURCE_MODE_ENABLED))
            session.commit()
        finally:
            session.close()

    def tearDown(self):
        self.engine.dispose()
        self.tmpdir.cleanup()

    def test_set_mode_and_toggle_endpoints(self):
        from fastapi.testclient import TestClient
        import scrollarr.app as app_module

        def override_get_db():
            db = self.TestSession()
            try:
                yield db
            finally:
                db.close()

        app_module.app.dependency_overrides[app_module.get_db] = override_get_db
        try:
            with patch.object(app_module, "story_manager", MagicMock()), patch.object(app_module, "job_manager", MagicMock()):
                client = TestClient(app_module.app)

                # Set to monitor_only
                r = client.post("/api/sources/royalroad/mode", json={"mode": "monitor_only"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["mode"], "monitor_only")
                self.assertTrue(r.json()["is_enabled"])

                # GET /api/sources exposes mode
                r_list = client.get("/api/sources")
                self.assertEqual(r_list.status_code, 200)
                rr_entry = next(s for s in r_list.json() if s["key"] == "royalroad")
                self.assertEqual(rr_entry["mode"], "monitor_only")
                self.assertTrue(rr_entry["is_enabled"])

                # Set to disabled
                r_off = client.post("/api/sources/royalroad/mode", json={"mode": "disabled"})
                self.assertEqual(r_off.status_code, 200)
                self.assertEqual(r_off.json()["mode"], "disabled")
                self.assertFalse(r_off.json()["is_enabled"])

                # Toggle from disabled -> enabled
                r_tog = client.post("/api/sources/royalroad/toggle")
                self.assertEqual(r_tog.status_code, 200)
                self.assertEqual(r_tog.json()["mode"], "enabled")
                self.assertTrue(r_tog.json()["is_enabled"])

                # Invalid mode -> 400
                r_bad = client.post("/api/sources/royalroad/mode", json={"mode": "invalid"})
                self.assertEqual(r_bad.status_code, 400)
        finally:
            app_module.app.dependency_overrides.pop(app_module.get_db, None)


if __name__ == "__main__":
    unittest.main()
