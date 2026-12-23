import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scrollarr.database import Base, Story, Chapter, EbookProfile
from scrollarr.sources.royalroad import RoyalRoadSource
from scrollarr.story_manager import StoryManager


SAMPLE_RR_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Thresholder | Royal Road</title>
    <link>https://www.royalroad.com/fiction/60396/thresholder</link>
    <description>&lt;p&gt;Perry steps through portals.&lt;/p&gt;</description>
    <dc:creator>Alexander Wales</dc:creator>
    <image>
      <url>https://www.royalroadcdn.com/public/covers-large/60396.jpg</url>
    </image>
    <item>
      <guid isPermaLink="true">https://www.royalroad.com/fiction/60396/thresholder/chapter/1004/chapter-4</guid>
      <link>https://www.royalroad.com/fiction/60396/thresholder/chapter/1004/chapter-4</link>
      <title>Chapter 4: Aftermath</title>
      <pubDate>Thu, 16 Jan 2025 14:30:00 GMT</pubDate>
    </item>
    <item>
      <guid isPermaLink="true">https://www.royalroad.com/fiction/60396/thresholder/chapter/1003/chapter-3</guid>
      <link>https://www.royalroad.com/fiction/60396/thresholder/chapter/1003/chapter-3</link>
      <title>Chapter 3: Clash</title>
      <pubDate>Tue, 14 Jan 2025 12:00:00 GMT</pubDate>
    </item>
    <item>
      <guid isPermaLink="true">https://www.royalroad.com/fiction/60396/thresholder-renamed/chapter/1002/chapter-2</guid>
      <link>https://www.royalroad.com/fiction/60396/thresholder-renamed/chapter/1002/chapter-2</link>
      <title>Chapter 2: Arrival</title>
      <pubDate>Sun, 12 Jan 2025 10:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""


class TestRoyalRoadRssParsing(unittest.TestCase):
    def setUp(self):
        self.rr = RoyalRoadSource()
        self.rr.requester.get = MagicMock()

    def test_get_rss_url_variants(self):
        self.assertEqual(
            self.rr.get_rss_url("https://www.royalroad.com/fiction/60396/thresholder"),
            "https://www.royalroad.com/fiction/syndication/60396",
        )
        self.assertEqual(
            self.rr.get_rss_url("https://www.royalroad.com/fiction/60396"),
            "https://www.royalroad.com/fiction/syndication/60396",
        )
        self.assertIsNone(self.rr.get_rss_url("https://example.com/other"))

    def test_check_updates_via_feed_parses_chronologically(self):
        self.rr.requester.get.return_value = MagicMock(text=SAMPLE_RR_RSS)
        chapters = self.rr.check_updates_via_feed("https://www.royalroad.com/fiction/60396/thresholder")

        self.rr.requester.get.assert_called_once_with(
            "https://www.royalroad.com/fiction/syndication/60396",
            source_key="royalroad-feed",
        )
        self.assertEqual(len(chapters), 3)
        # Oldest first
        self.assertEqual(chapters[0]["title"], "Chapter 2: Arrival")
        self.assertEqual(chapters[1]["title"], "Chapter 3: Clash")
        self.assertEqual(chapters[2]["title"], "Chapter 4: Aftermath")
        self.assertEqual(chapters[1]["published_date"].strftime("%Y-%m-%d"), "2025-01-14")
        self.assertEqual(chapters[2]["url"], "https://www.royalroad.com/fiction/60396/thresholder/chapter/1004/chapter-4")

    def test_check_updates_via_feed_rejects_challenge_html(self):
        self.rr.requester.get.return_value = MagicMock(
            text="<!DOCTYPE html><html><head><title>Just a moment...</title></head><body><h1>Checking your connection</h1></body></html>"
        )
        with self.assertRaises(RuntimeError):
            self.rr.check_updates_via_feed("https://www.royalroad.com/fiction/60396/thresholder")

    def test_check_updates_via_feed_can_be_disabled(self):
        self.rr.set_config({"use_rss_updates": False})
        result = self.rr.check_updates_via_feed("https://www.royalroad.com/fiction/60396/thresholder")
        self.assertIsNone(result)
        self.rr.requester.get.assert_not_called()

    def test_get_feed_updates_extracts_channel_metadata(self):
        self.rr.requester.get.return_value = MagicMock(text=SAMPLE_RR_RSS)
        feed_data = self.rr.get_feed_updates("https://www.royalroad.com/fiction/60396/thresholder")

        self.assertEqual(feed_data["metadata"]["title"], "Thresholder")
        self.assertEqual(feed_data["metadata"]["description"], "Perry steps through portals.")
        self.assertEqual(feed_data["metadata"]["author"], "Alexander Wales")
        self.assertEqual(
            feed_data["metadata"]["cover_url"],
            "https://www.royalroadcdn.com/public/covers-large/60396.jpg",
        )
        self.assertEqual(len(feed_data["chapters"]), 3)

    def test_real_royalroad_rss_bom_short_links_and_prefixed_titles(self):
        real_rss = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<rss version="2.0"><channel>'
            '<title>Thresholder</title>'
            '<link>https://www.royalroad.com/fiction/syndication/60396</link>'
            '<description>Latest updates of (Thresholder)</description>'
            '<language>en-US</language>'
            '<generator>Royal Road</generator>'
            '<item>'
            '<title>Thresholder - Chapter 153 - Life on the Range</title>'
            '<link>https://www.royalroad.com/fiction/chapter/2121225</link>'
            '<description>&lt;p&gt;He’d gone down to the general store.&lt;/p&gt;</description>'
            '<pubDate>Wed, 20 Jan 2025 18:00:00 GMT</pubDate>'
            '</item>'
            '</channel></rss>'
        )
        # Case 1: UTF-8 BOM in raw bytes (as served by Royal Road)
        raw_bytes = b'\xef\xbb\xbf' + real_rss.encode('utf-8')
        resp = MagicMock()
        resp.content = raw_bytes
        resp.text = raw_bytes.decode('iso-8859-1')  # Simulate requests' default text/xml decoding
        self.rr.requester.get.return_value = resp

        feed_data = self.rr.get_feed_updates("https://www.royalroad.com/fiction/60396/thresholder")
        self.assertEqual(feed_data["metadata"]["title"], "Thresholder")
        # Generic "Latest updates of (...)" boilerplate must not be stored as synopsis
        self.assertNotIn("description", feed_data["metadata"])
        self.assertEqual(len(feed_data["chapters"]), 1)
        self.assertEqual(feed_data["chapters"][0]["title"], "Chapter 153 - Life on the Range")
        self.assertEqual(feed_data["chapters"][0]["url"], "https://www.royalroad.com/fiction/chapter/2121225")
        self.assertEqual(self.rr.extract_chapter_id(feed_data["chapters"][0]["url"]), "2121225")

        # Case 2: Latin-1 misdecoded BOM passed directly as string
        latin1_bom_str = '\xef\xbb\xbf' + real_rss
        parsed2 = self.rr._parse_rss_feed_full(latin1_bom_str)
        self.assertEqual(parsed2["metadata"]["title"], "Thresholder")
        self.assertEqual(len(parsed2["chapters"]), 1)


class TestStoryManagerRssUpdates(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_rss.db")
        self.library_path = os.path.join(self.tmpdir.name, "library")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.TestSession = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        s = self.TestSession()
        s.add(EbookProfile(id=1, name="Standard", output_format="epub"))
        story = Story(
            title="Thresholder",
            author="Alexander Wales",
            source_url="https://www.royalroad.com/fiction/60396/thresholder",
            provider_name="royalroad",
            profile_id=1,
            is_monitored=True,
        )
        s.add(story)
        s.flush()
        s.add_all([
            Chapter(
                story_id=story.id,
                title="Chapter 1: Portal",
                source_url="https://www.royalroad.com/fiction/60396/thresholder/chapter/1001/chapter-1",
                index=1,
                volume_number=1,
                status="downloaded",
                is_downloaded=True,
            ),
            Chapter(
                story_id=story.id,
                title="Chapter 2: Arrival",
                source_url="https://www.royalroad.com/fiction/60396/thresholder/chapter/1002/chapter-2",
                index=2,
                volume_number=1,
                status="downloaded",
                is_downloaded=True,
            ),
        ])
        s.commit()
        self.story_id = story.id
        s.close()

        self.rr = RoyalRoadSource()
        self.rr.requester.get = MagicMock(return_value=MagicMock(text=SAMPLE_RR_RSS))
        self.rr.get_metadata = MagicMock(side_effect=AssertionError("Should not scrape HTML metadata during RSS check"))
        self.rr.get_chapter_list = MagicMock(side_effect=AssertionError("Should not scrape HTML chapter list during RSS check"))

        self.sm = StoryManager.__new__(StoryManager)
        self.sm.source_manager = MagicMock()
        self.sm.source_manager.get_provider_by_key.return_value = self.rr
        self.sm.source_manager.get_provider_for_url.return_value = self.rr
        self.sm.notification_manager = MagicMock()

        from scrollarr.library_manager import LibraryManager
        self.sm.library_manager = LibraryManager()

        self.patch_session_sm = patch("scrollarr.story_manager.SessionLocal", self.TestSession)
        self.patch_lib_root = patch.object(
            self.sm.library_manager, "get_library_root", return_value=Path(self.library_path)
        )
        self.patch_session_sm.start()
        self.patch_lib_root.start()

    def tearDown(self):
        self.patch_lib_root.stop()
        self.patch_session_sm.stop()
        self.engine.dispose()
        self.tmpdir.cleanup()

    def test_check_story_updates_uses_rss_without_html_scraping(self):
        # First poll: Chapter 2 matches by chapter ID (despite renamed slug!), Chapters 3 & 4 are added
        new_count = self.sm.check_story_updates(self.story_id)
        self.assertEqual(new_count, 2)
        self.rr.requester.get.assert_called_once_with(
            "https://www.royalroad.com/fiction/syndication/60396",
            source_key="royalroad-feed",
        )
        self.rr.get_metadata.assert_not_called()
        self.rr.get_chapter_list.assert_not_called()

        session = self.TestSession()
        try:
            chapters = session.query(Chapter).filter_by(story_id=self.story_id).order_by(Chapter.index).all()
            self.assertEqual(len(chapters), 4)
            self.assertEqual([c.index for c in chapters], [1, 2, 3, 4])
            self.assertEqual(chapters[1].title, "Chapter 2: Arrival")
            # Backfilled published_date for Chapter 2 without duplicating it
            self.assertIsNotNone(chapters[1].published_date)
            self.assertEqual(chapters[2].title, "Chapter 3: Clash")
            self.assertEqual(chapters[2].status, "pending")
            self.assertEqual(chapters[3].title, "Chapter 4: Aftermath")
            self.assertEqual(chapters[3].status, "pending")
        finally:
            session.close()

        self.sm.notification_manager.dispatch.assert_called_once()
        event_name, payload = self.sm.notification_manager.dispatch.call_args[0]
        self.assertEqual(event_name, "on_new_chapters")
        self.assertEqual(payload["new_chapters_count"], 2)

        # Second poll with identical RSS feed -> 0 new chapters, no duplicate notification
        self.sm.notification_manager.dispatch.reset_mock()
        new_count_2 = self.sm.check_story_updates(self.story_id)
        self.assertEqual(new_count_2, 0)
        self.sm.notification_manager.dispatch.assert_not_called()

    def test_corrupted_captcha_title_repaired_via_rss_on_update_and_repair_call(self):
        # Corrupt the story title & clear description as if a captcha page overwrote them
        session = self.TestSession()
        story = session.query(Story).filter_by(id=self.story_id).first()
        story.title = "One moment — Royal Road is checking your connection"
        story.description = ""
        story.cover_path = None
        session.commit()
        session.close()

        # Running repair_corrupted_titles restores title/description/cover via RSS without scraping HTML
        report = self.sm.repair_corrupted_titles()
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["repaired"], 1)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["details"][0]["new_title"], "Thresholder")
        self.assertEqual(report["details"][0]["via"], "rss")
        self.rr.get_metadata.assert_not_called()

        session = self.TestSession()
        story = session.query(Story).filter_by(id=self.story_id).first()
        self.assertEqual(story.title, "Thresholder")
        self.assertEqual(story.description, "Perry steps through portals.")
        self.assertEqual(story.cover_path, "https://www.royalroadcdn.com/public/covers-large/60396.jpg")

        # Corrupt again and verify regular check_story_updates ALSO heals it automatically
        story.title = "Just a moment..."
        session.commit()
        session.close()

        new_count = self.sm.check_story_updates(self.story_id)
        self.assertEqual(new_count, 2)
        session = self.TestSession()
        story = session.query(Story).filter_by(id=self.story_id).first()
        self.assertEqual(story.title, "Thresholder")
        session.close()

    def test_fill_missing_metadata_repairs_corrupted_title_via_rss(self):
        session = self.TestSession()
        story = session.query(Story).filter_by(id=self.story_id).first()
        story.title = "Attention Required! | Cloudflare"
        story.description = "Existing synopsis"
        session.commit()
        session.close()

        self.sm.fill_missing_metadata()
        self.rr.get_metadata.assert_not_called()

        session = self.TestSession()
        story = session.query(Story).filter_by(id=self.story_id).first()
        self.assertEqual(story.title, "Thresholder")
        session.close()


if __name__ == "__main__":
    unittest.main()
