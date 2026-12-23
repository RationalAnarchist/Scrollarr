import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch, MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scrollarr.database import Base, Story, Chapter, DownloadHistory, EbookProfile
from scrollarr.ebook_builder import EbookBuilder, _build_epub_source_footer
from scrollarr.sources.ao3 import AO3Source
from scrollarr.sources.royalroad import RoyalRoadSource
from scrollarr.sources.scribblehub import ScribbleHubSource
from scrollarr.sources.spacebattles import SpaceBattlesSource
from scrollarr.story_manager import StoryManager


SAMPLE_RR_STORY_HTML = """
<!DOCTYPE html>
<html>
<head><title>Thresholder | Royal Road</title></head>
<body>
    <div class="fic-header">
        <h1>Thresholder</h1>
        <h4><span>by </span><a href="/profile/999">Alexander Wales</a></h4>
        <img class="thumbnail" src="https://www.royalroadcdn.com/public/covers-large/60396.jpg" />
    </div>
    <div class="description">
        <div class="hidden-content"><p>Perry steps through portals.</p></div>
    </div>
    <span class="label">ONGOING</span>
    <div class="tags"><span class="fiction-tag">Portal Fantasy</span></div>
    <table id="chapters">
        <tr class="chapter-row">
            <td><a href="/fiction/60396/thresholder/chapter/1001/chapter-1">Chapter 1: Portal</a></td>
            <td><time datetime="2025-01-10T10:00:00Z">Jan 10, 2025</time></td>
        </tr>
        <tr class="chapter-row">
            <td><a href="/fiction/60396/thresholder/chapter/1002/chapter-2">Chapter 2: Arrival</a></td>
            <td><time datetime="2025-01-12T10:00:00Z">Jan 12, 2025</time></td>
        </tr>
    </table>
</body>
</html>
"""

SAMPLE_RR_CHAPTER_1_HTML = """
<!DOCTYPE html>
<html>
<head>
    <title>Chapter 1: Portal - Thresholder | Royal Road</title>
    <style>.hiddenAntiScrape { display: none; }</style>
</head>
<body>
    <div class="fic-header">
        <h2><a href="/fiction/60396/thresholder">Thresholder</a></h2>
        <h1>Chapter 1: Portal</h1>
        <h4><a href="/profile/999">Alexander Wales</a></h4>
        <img src="https://www.royalroadcdn.com/public/covers-large/60396.jpg" />
    </div>
    <div class="chapter-header">
        <time datetime="2025-01-10T10:00:00Z">Jan 10, 2025</time>
    </div>
    <div class="chapter-inner chapter-content">
        <p>Perry stepped through the glowing doorway.</p>
        <span class="hiddenAntiScrape">Stolen content notice.</span>
        <div class="nav-buttons"><a href="/next">Next Chapter</a></div>
        <p>The world beyond smelled of rain.</p>
    </div>
</body>
</html>
"""

SAMPLE_RR_CHAPTER_2_RENAMED_SLUG_HTML = """
<!DOCTYPE html>
<html>
<head>
    <title>Chapter 2: Arrival - Thresholder | Royal Road</title>
</head>
<body>
    <div class="fic-header">
        <h2><a href="/fiction/60396/thresholder-book-1">Thresholder</a></h2>
        <h1>Chapter 2: Arrival</h1>
        <h4><a href="/profile/999">Alexander Wales</a></h4>
    </div>
    <div class="chapter-inner chapter-content">
        <p>He looked up at two moons.</p>
    </div>
</body>
</html>
"""


class TestEbookSourceLinks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.builder = EbookBuilder()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_epub_includes_end_of_chapter_links_and_dc_source(self):
        out_path = os.path.join(self.tmpdir.name, "linked.epub")
        chapters = [
            {
                "title": "Chapter 1",
                "content": "<p>Hello world.</p>",
                "url": "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001/ch-1?ref=1&a=2",
            }
        ]
        story_url = "https://www.royalroad.com/fiction/60396/thresholder"

        self.builder.make_epub(
            "Thresholder",
            "Alexander Wales",
            chapters,
            out_path,
            story_url=story_url,
            include_source_links=True,
        )

        self.assertTrue(os.path.exists(out_path))
        with zipfile.ZipFile(out_path, "r") as zf:
            names = zf.namelist()
            chap_name = [n for n in names if n.endswith("chapter_1.xhtml")][0]
            chap_xml = zf.read(chap_name).decode("utf-8")
            opf_name = [n for n in names if n.endswith(".opf")][0]
            opf_xml = zf.read(opf_name).decode("utf-8")

        self.assertIn("scrollarr-source-footer", chap_xml)
        self.assertIn("View chapter on Royal Road", chap_xml)
        self.assertIn("Story page", chap_xml)
        # Ensure & was properly XML-escaped in XHTML href
        self.assertIn("ref=1&amp;a=2", chap_xml)
        self.assertIn(story_url, chap_xml)
        self.assertIn("style/nav.css", chap_xml)
        self.assertIn(story_url, opf_xml)

    def test_epub_can_disable_source_links(self):
        out_path = os.path.join(self.tmpdir.name, "nolinks.epub")
        chapters = [
            {
                "title": "Chapter 1",
                "content": "<p>Hello world.</p>",
                "url": "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001",
            }
        ]
        self.builder.make_epub(
            "Thresholder",
            "Alexander Wales",
            chapters,
            out_path,
            story_url="https://www.royalroad.com/fiction/60396/thresholder",
            include_source_links=False,
        )

        with zipfile.ZipFile(out_path, "r") as zf:
            chap_name = [n for n in zf.namelist() if n.endswith("chapter_1.xhtml")][0]
            chap_xml = zf.read(chap_name).decode("utf-8")
        self.assertNotIn("scrollarr-source-footer", chap_xml)

    def test_footer_ignores_non_http_urls(self):
        self.assertEqual(_build_epub_source_footer("javascript:alert(1)", "ftp://bad.example"), "")

    def test_pdf_builds_with_source_links(self):
        out_path = os.path.join(self.tmpdir.name, "linked.pdf")
        chapters = [
            {
                "title": "Chapter 1",
                "content": "<p>Hello PDF world.</p>",
                "url": "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001",
            }
        ]
        self.builder.make_pdf(
            "Thresholder",
            "Alexander Wales",
            chapters,
            out_path,
            story_url="https://www.royalroad.com/fiction/60396/thresholder",
            include_source_links=True,
        )
        self.assertTrue(os.path.exists(out_path))
        self.assertGreater(os.path.getsize(out_path), 500)


class TestRoyalRoadClippedParsing(unittest.TestCase):
    def setUp(self):
        self.rr = RoyalRoadSource()
        self.rr.requester.get = MagicMock(side_effect=AssertionError("Clipper must not make network calls"))

    def test_parse_clipped_chapter_page(self):
        url = "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001/chapter-1"
        parsed = self.rr.parse_clipped_page(url, SAMPLE_RR_CHAPTER_1_HTML)

        self.assertEqual(parsed["page_type"], "chapter")
        self.assertEqual(parsed["story_url"], "https://www.royalroad.com/fiction/60396/thresholder")
        self.assertEqual(parsed["story_id_hint"], "60396")
        self.assertEqual(parsed["story_metadata"]["title"], "Thresholder")
        self.assertEqual(parsed["story_metadata"]["author"], "Alexander Wales")
        self.assertEqual(parsed["chapter"]["title"], "Chapter 1: Portal")
        self.assertEqual(parsed["chapter"]["chapter_id_hint"], "1001")
        self.assertIn("Perry stepped through the glowing doorway.", parsed["chapter"]["content"])
        self.assertNotIn("Stolen content notice.", parsed["chapter"]["content"])
        self.assertNotIn("Next Chapter", parsed["chapter"]["content"])
        self.rr.requester.get.assert_not_called()

    def test_parse_clipped_story_overview_page(self):
        url = "https://www.royalroad.com/fiction/60396/thresholder/"
        parsed = self.rr.parse_clipped_page(url, SAMPLE_RR_STORY_HTML)

        self.assertEqual(parsed["page_type"], "story")
        self.assertEqual(parsed["story_url"], "https://www.royalroad.com/fiction/60396/thresholder")
        self.assertEqual(parsed["story_metadata"]["title"], "Thresholder")
        self.assertEqual(parsed["story_metadata"]["author"], "Alexander Wales")
        self.assertEqual(len(parsed["chapters"]), 2)
        self.assertEqual(parsed["chapters"][0]["title"], "Chapter 1: Portal")
        self.rr.requester.get.assert_not_called()

    def test_rejects_challenge_page_html(self):
        challenge_html = "<html><head><title>Just a moment...</title></head><body><h1>Checking your connection</h1></body></html>"
        with self.assertRaises(RuntimeError):
            self.rr.parse_clipped_page(
                "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001",
                challenge_html,
            )


class TestStoryManagerClipPage(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_clip.db")
        self.library_path = os.path.join(self.tmpdir.name, "library")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.TestSession = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        # Create default Standard profile (ID 1)
        s = self.TestSession()
        s.add(EbookProfile(id=1, name="Standard", output_format="epub"))
        s.commit()
        s.close()

        self.sm = StoryManager.__new__(StoryManager)
        self.sm.source_manager = MagicMock()
        self.rr = RoyalRoadSource()
        self.ao3 = AO3Source()
        self.sh = ScribbleHubSource()
        self.sb = SpaceBattlesSource()
        self._providers = [self.rr, self.ao3, self.sh, self.sb]
        self.sm.source_manager.get_provider_for_url.side_effect = (
            lambda u: next((p for p in self._providers if p.identify(u)), None)
        )
        self.sm.notification_manager = MagicMock()

        from scrollarr.library_manager import LibraryManager
        self.sm.library_manager = LibraryManager()
        self.sm._process_chapter_images = lambda content, story, chapter_path: content

        self.patch_session_sm = patch("scrollarr.story_manager.SessionLocal", self.TestSession)
        self.patch_session_eb = patch("scrollarr.database.SessionLocal", self.TestSession)
        self.patch_lib_root = patch.object(
            self.sm.library_manager, "get_library_root", return_value=Path(self.library_path)
        )
        self.patch_session_sm.start()
        self.patch_session_eb.start()
        self.patch_lib_root.start()

    def tearDown(self):
        self.patch_lib_root.stop()
        self.patch_session_eb.stop()
        self.patch_session_sm.stop()
        self.engine.dispose()
        self.tmpdir.cleanup()

    def test_clip_new_chapter_creates_story_then_matches_by_fiction_id(self):
        # 1. Clip Chapter 1 -> creates new Story + Chapter 1
        res1 = self.sm.clip_page(
            url="https://www.royalroad.com/fiction/60396/thresholder/chapter/1001/chapter-1",
            html_content=SAMPLE_RR_CHAPTER_1_HTML,
        )
        self.assertTrue(res1["story_created"])
        self.assertTrue(res1["chapter_created"])
        self.assertEqual(res1["story_title"], "Thresholder")
        self.assertEqual(res1["chapter_title"], "Chapter 1: Portal")
        self.assertEqual(res1["chapter_index"], 1)

        # 2. Clip Chapter 2 with a CHANGED slug -> matches SAME story via fiction ID 60396
        res2 = self.sm.clip_page(
            url="https://www.royalroad.com/fiction/60396/thresholder-book-1/chapter/1002/chapter-2",
            html_content=SAMPLE_RR_CHAPTER_2_RENAMED_SLUG_HTML,
        )
        self.assertFalse(res2["story_created"])
        self.assertEqual(res2["story_id"], res1["story_id"])
        self.assertTrue(res2["chapter_created"])
        self.assertEqual(res2["chapter_index"], 2)

        # Verify DB state and saved files
        session = self.TestSession()
        try:
            stories = session.query(Story).all()
            self.assertEqual(len(stories), 1)
            chapters = session.query(Chapter).filter_by(story_id=stories[0].id).order_by(Chapter.index).all()
            self.assertEqual(len(chapters), 2)
            self.assertTrue(all(c.is_downloaded and c.status == "downloaded" for c in chapters))
            self.assertTrue(os.path.exists(chapters[0].local_path))
            self.assertTrue(os.path.exists(chapters[1].local_path))
            history_count = session.query(DownloadHistory).count()
            self.assertEqual(history_count, 2)
        finally:
            session.close()

        # 3. Compile clipped story to EPUB and verify footer link is present
        eb = EbookBuilder()
        with patch.object(eb.library_manager, "get_library_root", return_value=Path(self.library_path)):
            epub_path = eb.compile_full_story(res1["story_id"])
        self.assertTrue(os.path.exists(epub_path))
        with zipfile.ZipFile(epub_path, "r") as zf:
            ch1_xml = zf.read([n for n in zf.namelist() if n.endswith("chapter_1.xhtml")][0]).decode("utf-8")
            self.assertIn("Perry stepped through the glowing doorway.", ch1_xml)
            self.assertIn("View chapter on Royal Road", ch1_xml)
            self.assertIn("https://www.royalroad.com/fiction/60396/thresholder/chapter/1001/chapter-1", ch1_xml)

    def test_clip_story_overview_then_fill_pending_chapter(self):
        # 1. Clip story overview page -> imports story + 2 pending chapters
        res_story = self.sm.clip_page(
            url="https://www.royalroad.com/fiction/60396/thresholder",
            html_content=SAMPLE_RR_STORY_HTML,
        )
        self.assertTrue(res_story["story_created"])
        self.assertEqual(res_story["page_type"], "story")
        self.assertEqual(res_story["chapters_added"], 2)

        # 2. Clip chapter 2 -> fills existing pending Chapter 2 (no duplicate!)
        res_ch2 = self.sm.clip_page(
            url="https://www.royalroad.com/fiction/60396/thresholder/chapter/1002/chapter-2",
            html_content=SAMPLE_RR_CHAPTER_2_RENAMED_SLUG_HTML,
        )
        self.assertFalse(res_ch2["story_created"])
        self.assertFalse(res_ch2["chapter_created"])
        self.assertEqual(res_ch2["story_id"], res_story["story_id"])
        self.assertEqual(res_ch2["chapter_index"], 2)

        session = self.TestSession()
        try:
            chapters = session.query(Chapter).filter_by(story_id=res_story["story_id"]).order_by(Chapter.index).all()
            self.assertEqual(len(chapters), 2)
            self.assertEqual(chapters[0].status, "pending")
            self.assertEqual(chapters[1].status, "downloaded")
            self.assertTrue(chapters[1].is_downloaded)
        finally:
            session.close()

    def test_clip_generic_site_fallback(self):
        generic_html = """
        <html>
            <head>
                <title>My Indie Serial</title>
                <meta name="author" content="Jane Doe" />
            </head>
            <body>
                <nav>Menu</nav>
                <article>
                    <h1>Part One</h1>
                    <p>A quiet morning by the sea.</p>
                </article>
            </body>
        </html>
        """
        res = self.sm.clip_page(
            url="https://indiefiction.example.com/posts/part-1",
            html_content=generic_html,
        )
        self.assertTrue(res["story_created"])
        self.assertEqual(res["story_title"], "My Indie Serial")
        self.assertEqual(res["chapter_title"], "Part One")

    def test_clip_ao3_single_chapter_strips_site_ui_and_header(self):
        ao3_html = """
        <!DOCTYPE html>
        <html>
        <head><title>Chapter 3 - My AO3 Fic - SomeAuthor [Archive of Our Own]</title></head>
        <body>
            <header id="header">
                <h1 class="heading"><a href="/">Archive of Our Own</a></h1>
                <nav><a href="/browse">Browse</a><a href="/search">Search</a></nav>
            </header>
            <div class="flash notice">Site banner message here</div>
            <div id="workskin">
                <div class="preface group">
                    <h2 class="title heading">My AO3 Fic</h2>
                    <h3 class="byline heading"><a rel="author" href="/users/SomeAuthor">SomeAuthor</a></h3>
                    <div class="summary module"><blockquote class="userstuff summary"><p>A great summary.</p></blockquote></div>
                </div>
                <div id="chapters">
                    <div class="chapter" id="chapter-3">
                        <div class="chapter preface group">
                            <h3 class="title"><a href="/works/17096885/chapters/40206899">Chapter 3</a>: The Turning Point</h3>
                        </div>
                        <div class="userstuff module" role="article">
                            <h3 class="landmark heading" id="work">Chapter Text</h3>
                            <p>This is the actual AO3 chapter prose.</p>
                            <p>Second paragraph of the chapter.</p>
                        </div>
                    </div>
                </div>
            </div>
            <div id="feedback"><p>Kudos and comments UI</p></div>
        </body>
        </html>
        """
        res = self.sm.clip_page(
            url="https://archiveofourown.org/works/17096885/chapters/40206899?view_adult=true#workskin",
            html_content=ao3_html,
        )
        self.assertTrue(res["story_created"])
        self.assertEqual(res["story_title"], "My AO3 Fic")
        self.assertEqual(res["story_url"], "https://archiveofourown.org/works/17096885")
        self.assertEqual(res["chapter_title"], "Chapter 3 : The Turning Point".replace(" :", ":"))

        session = self.TestSession()
        try:
            chap = session.query(Chapter).filter_by(id=res["chapter_id"]).first()
            saved_html = Path(chap.local_path).read_text(encoding="utf-8")
            self.assertIn("This is the actual AO3 chapter prose.", saved_html)
            self.assertIn("Second paragraph of the chapter.", saved_html)
            self.assertNotIn("Archive of Our Own", saved_html)
            self.assertNotIn("Site banner message", saved_html)
            self.assertNotIn("Kudos and comments UI", saved_html)
            self.assertNotIn("Chapter Text", saved_html)
        finally:
            session.close()

    def test_clip_ao3_full_work_saves_all_chapters(self):
        ao3_full_html = """
        <html>
        <body>
            <header><h1 class="heading">Archive of Our Own</h1></header>
            <div id="workskin">
                <h2 class="title heading">Multi-Chapter AO3 Work</h2>
                <h3 class="byline heading"><a href="/users/Writer">Writer</a></h3>
                <div id="chapters">
                    <div class="chapter" id="chapter-1">
                        <div class="chapter preface"><h3 class="title"><a href="/works/99999/chapters/101">Chapter 1</a>: Start</h3></div>
                        <div class="userstuff"><h3 class="landmark">Chapter Text</h3><p>First chapter text.</p></div>
                    </div>
                    <div class="chapter" id="chapter-2">
                        <div class="chapter preface"><h3 class="title"><a href="/works/99999/chapters/102">Chapter 2</a>: Finish</h3></div>
                        <div class="userstuff"><h3 class="landmark">Chapter Text</h3><p>Second chapter text.</p></div>
                    </div>
                </div>
            </div>
        </body>
        </html>
        """
        res = self.sm.clip_page(
            url="https://archiveofourown.org/works/99999?view_full_work=true",
            html_content=ao3_full_html,
        )
        self.assertEqual(res["page_type"], "chapters")
        self.assertEqual(res["story_title"], "Multi-Chapter AO3 Work")
        self.assertEqual(res["chapters_saved"], 2)

        session = self.TestSession()
        try:
            chaps = session.query(Chapter).filter_by(story_id=res["story_id"]).order_by(Chapter.index).all()
            self.assertEqual(len(chaps), 2)
            self.assertIn("First chapter text.", Path(chaps[0].local_path).read_text(encoding="utf-8"))
            self.assertIn("Second chapter text.", Path(chaps[1].local_path).read_text(encoding="utf-8"))
            self.assertNotIn("Archive of Our Own", Path(chaps[0].local_path).read_text(encoding="utf-8"))
        finally:
            session.close()

    def test_clip_scribblehub_and_spacebattles_extract_chapter_only(self):
        sh_html = """
        <html><body>
            <header><h1>Scribble Hub</h1></header>
            <div class="chp_byauthor">
                <a href="https://www.scribblehub.com/series/555/my-sh-story/">My SH Story</a>
                <a href="https://www.scribblehub.com/profile/1/shauthor/">SHAuthor</a>
            </div>
            <div class="chapter-title">Chapter 7: Dawn</div>
            <div id="chp_raw"><p>Scribble Hub chapter body.</p></div>
            <footer>Footer noise</footer>
        </body></html>
        """
        res_sh = self.sm.clip_page(
            url="https://www.scribblehub.com/read/555-my-sh-story/chapter/777/",
            html_content=sh_html,
        )
        self.assertEqual(res_sh["story_title"], "My SH Story")
        self.assertEqual(res_sh["chapter_title"], "Chapter 7: Dawn")

        sb_html = """
        <html><body>
            <header><h1>SpaceBattles</h1></header>
            <h1 class="p-title-value">Worm Alt-Power</h1>
            <div class="p-description"><a class="username">SBWriter</a></div>
            <article class="message" id="js-post-88888">
                <span class="threadmarkLabel">Arc 1.1</span>
                <div class="bbWrapper"><p>Forum chapter body.</p></div>
            </article>
        </body></html>
        """
        res_sb = self.sm.clip_page(
            url="https://forums.spacebattles.com/threads/worm-alt-power.12345/post-88888",
            html_content=sb_html,
        )
        self.assertEqual(res_sb["story_title"], "Worm Alt-Power")
        self.assertEqual(res_sb["chapter_title"], "Arc 1.1")


class TestClipApiEndpoint(unittest.TestCase):
    def test_options_cors_and_post_clip(self):
        from fastapi.testclient import TestClient
        import scrollarr.app as app_module

        fake_result = {
            "page_type": "chapter",
            "story_id": 42,
            "story_title": "Thresholder",
            "story_url": "https://www.royalroad.com/fiction/60396/thresholder",
            "story_created": False,
            "chapter_id": 7,
            "chapter_title": "Chapter 1",
            "chapter_index": 1,
            "chapter_created": True,
            "message": "Added 'Chapter 1' to 'Thresholder'.",
        }
        mock_sm = MagicMock()
        mock_sm.clip_page.return_value = fake_result

        client = TestClient(app_module.app)
        with patch.object(app_module, "story_manager", mock_sm), patch.object(
            app_module, "startup_finished", True
        ):
            # 1. Preflight OPTIONS works with CORS + Private Network headers
            opt_resp = client.options(
                "/api/clip",
                headers={
                    "Origin": "https://www.royalroad.com",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Content-Type, X-Api-Key",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            self.assertEqual(opt_resp.status_code, 204)
            self.assertEqual(opt_resp.headers.get("access-control-allow-origin"), "https://www.royalroad.com")
            self.assertEqual(opt_resp.headers.get("access-control-allow-private-network"), "true")

            # 2. POST /api/clip succeeds with CORS header
            api_key = app_module.config_manager.get("api_key", "")
            post_resp = client.post(
                "/api/clip",
                json={"url": "https://www.royalroad.com/fiction/60396/thresholder/chapter/1001", "html": "<p>Hi</p>"},
                headers={"Origin": "https://www.royalroad.com", "X-Api-Key": api_key},
            )
            self.assertEqual(post_resp.status_code, 200)
            self.assertEqual(post_resp.json()["story_id"], 42)
            self.assertEqual(post_resp.headers.get("access-control-allow-origin"), "https://www.royalroad.com")
            mock_sm.clip_page.assert_called_once()

            # 3. GET /clip receiver page renders
            clip_page = client.get("/clip", headers={"X-Api-Key": api_key})
            self.assertEqual(clip_page.status_code, 200)
            self.assertIn("Send to Scrollarr", clip_page.text)


if __name__ == "__main__":
    unittest.main()
