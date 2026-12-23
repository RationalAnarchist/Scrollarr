import os
import sys
import unittest
from types import SimpleNamespace

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scrollarr.app import app, get_db, resolve_story_source_info
from scrollarr.config import config_manager
from scrollarr.database import Base, Source, Story, Chapter, EbookProfile


class TestUiQolImprovements(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def override_get_db():
            db = self.TestingSessionLocal()
            try:
                yield db
            finally:
                db.close()

        self.prev_override = app.dependency_overrides.get(get_db)
        app.dependency_overrides[get_db] = override_get_db

        self.original_config = config_manager.config.copy()
        config_manager.config["local_auth_disabled"] = True
        config_manager.config["setup_complete"] = True
        config_manager.config["auth_method"] = "None"

        self.client = TestClient(app)
        self.db = self.TestingSessionLocal()
        self.db.add(EbookProfile(id=1, name="Standard", output_format="epub"))
        self.db.add_all([
            Source(name="Royal Road", key="royalroad", is_enabled=True),
            Source(name="Archive of Our Own", key="ao3", is_enabled=True),
            Source(name="Discord Channel", key="discord", is_enabled=True),
        ])
        self.db.commit()

    def tearDown(self):
        config_manager.config = self.original_config
        if self.prev_override is not None:
            app.dependency_overrides[get_db] = self.prev_override
        else:
            app.dependency_overrides.pop(get_db, None)

        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_resolve_story_source_info_handles_provider_key_url_fallback_and_variants(self):
        rr_explicit = SimpleNamespace(provider_name="royalroad", source_url="https://www.royalroad.com/fiction/12345/test")
        info = resolve_story_source_info(rr_explicit)
        self.assertEqual(info["key"], "royalroad")
        self.assertEqual(info["label"], "Royal Road")
        self.assertEqual(info["name"], "Royal Road")

        # Legacy story with provider_name=None resolved from URL
        rr_legacy = SimpleNamespace(provider_name=None, source_url="https://www.royalroad.com/fiction/67890/legacy")
        info = resolve_story_source_info(rr_legacy)
        self.assertEqual(info["key"], "royalroad")
        self.assertEqual(info["label"], "Royal Road")

        # AO3 uses compact badge label with full tooltip name
        ao3_story = SimpleNamespace(provider_name=None, source_url="https://archiveofourown.org/works/99999")
        info = resolve_story_source_info(ao3_story)
        self.assertEqual(info["key"], "ao3")
        self.assertEqual(info["label"], "AO3")
        self.assertEqual(info["name"], "Archive of Our Own")

        # FictionPress vs FanFiction.net distinction
        fp_story = SimpleNamespace(provider_name="fanfiction", source_url="https://www.fictionpress.com/s/111/1/")
        info = resolve_story_source_info(fp_story)
        self.assertEqual(info["label"], "FictionPress")

        # Discord scheme
        discord_story = SimpleNamespace(provider_name=None, source_url="discord://123456789")
        info = resolve_story_source_info(discord_story)
        self.assertEqual(info["key"], "discord")
        self.assertEqual(info["label"], "Discord")

        # Unknown domain fallback strips www.
        custom_story = SimpleNamespace(provider_name=None, source_url="https://www.example-fiction.org/story/1")
        info = resolve_story_source_info(custom_story)
        self.assertEqual(info["label"], "example-fiction.org")

    def test_library_page_shows_source_indicator_on_cards_and_list_rows(self):
        rr_story = Story(
            title="Mother of Learning",
            author="nobody103",
            source_url="https://www.royalroad.com/fiction/21220/mother-of-learning",
            provider_name=None,  # Verify URL fallback works on rendered page too
            profile_id=1,
        )
        ao3_story = Story(
            title="AO3 Story",
            author="Author",
            source_url="https://archiveofourown.org/works/12345",
            provider_name="ao3",
            profile_id=1,
        )
        self.db.add_all([rr_story, ao3_story])
        self.db.commit()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        soup = BeautifulSoup(resp.text, "html.parser")

        # Grid view cards
        grid = soup.find(id="story-grid")
        self.assertIsNotNone(grid)

        rr_card = grid.find("div", attrs={"data-source-key": "royalroad"})
        self.assertIsNotNone(rr_card)
        rr_badge = rr_card.find("span", class_="source-badge")
        self.assertIsNotNone(rr_badge)
        self.assertEqual(rr_badge.get_text(strip=True), "Royal Road")
        self.assertEqual(rr_badge.get("title"), "Source: Royal Road")

        ao3_card = grid.find("div", attrs={"data-source-key": "ao3"})
        self.assertIsNotNone(ao3_card)
        ao3_badge = ao3_card.find("span", class_="source-badge")
        self.assertIsNotNone(ao3_badge)
        self.assertEqual(ao3_badge.get_text(strip=True), "AO3")
        self.assertEqual(ao3_badge.get("title"), "Source: Archive of Our Own")

        # List view rows
        tbody = soup.find(id="stories-tbody")
        self.assertIsNotNone(tbody)
        rr_row = tbody.find("tr", attrs={"data-source-key": "royalroad"})
        self.assertIsNotNone(rr_row)
        self.assertIn("Royal Road", rr_row.get_text())

        ao3_row = tbody.find("tr", attrs={"data-source-key": "ao3"})
        self.assertIsNotNone(ao3_row)
        self.assertIn("AO3", ao3_row.get_text())

    def test_story_page_renders_chapter_links_for_web_urls_and_skips_non_http(self):
        rr_story = Story(
            title="RR Story",
            author="Writer",
            source_url="https://www.royalroad.com/fiction/60396/thresholder",
            provider_name="royalroad",
            profile_id=1,
        )
        self.db.add(rr_story)
        self.db.commit()

        ch1_url = "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001/chapter-1"
        ch2_url = "https://www.royalroad.com/fiction/60396/thresholder/chapter/1002/chapter-2"
        ch1 = Chapter(
            story_id=rr_story.id,
            title="Chapter 1: Downloaded",
            source_url=ch1_url,
            index=1,
            volume_number=1,
            status="downloaded",
        )
        ch2 = Chapter(
            story_id=rr_story.id,
            title="Chapter 2: Pending from RSS",
            source_url=ch2_url,
            index=2,
            volume_number=1,
            status="pending",
        )
        self.db.add_all([ch1, ch2])
        self.db.commit()

        resp = self.client.get(f"/story/{rr_story.id}")
        self.assertEqual(resp.status_code, 200)
        soup = BeautifulSoup(resp.text, "html.parser")

        # Story header shows resolved source name
        story_link = soup.find("a", href=rr_story.source_url)
        self.assertIsNotNone(story_link)
        self.assertEqual(story_link.get_text(strip=True), "Royal Road")

        # Both downloaded and pending chapters have clickable title links and action external links
        for ch, expected_url in [(ch1, ch1_url), (ch2, ch2_url)]:
            row = soup.find("tr", attrs={"data-chapter-id": str(ch.id)})
            self.assertIsNotNone(row)

            title_link = row.find("a", class_="chapter-title")
            self.assertIsNotNone(title_link)
            self.assertEqual(title_link.get("href"), expected_url)
            self.assertEqual(title_link.get("target"), "_blank")
            self.assertIn("noopener", title_link.get("rel", []))
            self.assertEqual(title_link.get_text(strip=True), ch.title)

            action_link = row.find("a", class_="chapter-source-link")
            self.assertIsNotNone(action_link)
            self.assertEqual(action_link.get("href"), expected_url)
            self.assertEqual(action_link.get("target"), "_blank")

        # Non-HTTP chapter URL (e.g. discord://) should NOT render as a web link
        discord_story = Story(
            title="Discord Channel",
            author="Server",
            source_url="discord://123456",
            provider_name="discord",
            profile_id=1,
        )
        self.db.add(discord_story)
        self.db.commit()
        d_ch = Chapter(
            story_id=discord_story.id,
            title="EPUB Attachment",
            source_url="discord://123456/789012",
            index=1,
            volume_number=1,
            status="downloaded",
        )
        self.db.add(d_ch)
        self.db.commit()

        resp_d = self.client.get(f"/story/{discord_story.id}")
        self.assertEqual(resp_d.status_code, 200)
        soup_d = BeautifulSoup(resp_d.text, "html.parser")
        d_row = soup_d.find("tr", attrs={"data-chapter-id": str(d_ch.id)})
        self.assertIsNotNone(d_row)
        self.assertIsNone(d_row.find("a", class_="chapter-title"))
        self.assertIsNotNone(d_row.find("span", class_="chapter-title"))
        self.assertIsNone(d_row.find("a", class_="chapter-source-link"))


if __name__ == "__main__":
    unittest.main()
