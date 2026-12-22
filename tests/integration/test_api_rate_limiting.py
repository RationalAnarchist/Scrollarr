import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scrollarr.app import app, get_db
from scrollarr.config import config_manager
from scrollarr.database import Base, Source, Story, Chapter
from scrollarr.rate_limiter import rate_limiter, RateLimitError


class TestApiRateLimitingAndMonitoring(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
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

    def tearDown(self):
        config_manager.config = self.original_config
        if self.prev_override is not None:
            app.dependency_overrides[get_db] = self.prev_override
        else:
            app.dependency_overrides.pop(get_db, None)

        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()
        rate_limiter.reset()

    def test_sources_endpoint_returns_rate_limit_status_stats_and_merge_preserves_cookies(self):
        ao3 = Source(
            name="Archive of Our Own",
            key="ao3",
            is_enabled=True,
            config=json.dumps({
                "cookies": "_session_id=secret123",
                "_stats": {"prev_pending": 1, "last_pending": 1},
            }),
        )
        self.db.add(ao3)
        st = Story(title="AO3 Fic", author="A", source_url="https://archiveofourown.org/works/1", provider_name="ao3", is_monitored=True)
        self.db.add(st)
        self.db.commit()
        self.db.add_all([
            Chapter(title="Ch 1", source_url="https://archiveofourown.org/works/1/chapters/1", story_id=st.id, status="downloaded"),
            Chapter(title="Ch 2", source_url="https://archiveofourown.org/works/1/chapters/2", story_id=st.id, status="pending"),
            Chapter(title="Ch 3", source_url="https://archiveofourown.org/works/1/chapters/3", story_id=st.id, status="pending"),
            Chapter(title="Ch 4", source_url="https://archiveofourown.org/works/1/chapters/4", story_id=st.id, status="pending"),
        ])
        self.db.commit()

        # GET /api/sources exposes library stats, 24h backlog delta, and rate limit status
        res = self.client.get("/api/sources")
        self.assertEqual(res.status_code, 200)
        sources = res.json()
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["key"], "ao3")
        self.assertTrue(sources[0]["has_extra_config"])
        self.assertEqual(sources[0]["rate_limit"]["rate_limit_requests_per_minute"], 10)
        self.assertEqual(sources[0]["stats"]["story_count"], 1)
        self.assertEqual(sources[0]["stats"]["chapter_count"], 4)
        self.assertEqual(sources[0]["stats"]["pending_chapter_count"], 3)
        self.assertEqual(sources[0]["stats"]["backlog_delta_24h"], 2)  # 3 now - 1 yesterday = +2

        # POST /api/sources/ao3/config with _merge=True updates rate limits without erasing cookies
        with patch("scrollarr.app.story_manager") as mock_sm, patch("scrollarr.app.job_manager") as mock_jm:
            mock_jm.story_manager = MagicMock()
            update_res = self.client.post(
                "/api/sources/ao3/config",
                json={
                    "_merge": True,
                    "rate_limit_requests_per_minute": 8,
                    "rate_limit_min_interval_seconds": 6.5,
                    "max_polls_per_cycle": 5,
                },
            )
            self.assertEqual(update_res.status_code, 200)

        self.db.expire_all()
        updated = self.db.query(Source).filter(Source.key == "ao3").first()
        saved_cfg = json.loads(updated.config)
        self.assertEqual(saved_cfg["cookies"], "_session_id=secret123")
        self.assertEqual(saved_cfg["rate_limit_requests_per_minute"], 8)
        self.assertEqual(saved_cfg["rate_limit_min_interval_seconds"], 6.5)
        self.assertEqual(saved_cfg["max_polls_per_cycle"], 5)

        # Live rate limiter reflects the updated limit immediately
        self.assertEqual(rate_limiter.get_effective_limits("ao3")["rate_limit_requests_per_minute"], 8)

    def test_reset_rate_limit_endpoint_clears_error_state_and_adaptive_limits(self):
        ao3 = Source(
            name="Archive of Our Own",
            key="ao3",
            is_enabled=True,
            config=json.dumps({
                "cookies": "_session_id=keepme",
                "_adaptive": {"adaptive_rpm": 3, "in_error_state": True, "error_reason": "Too many 429s"},
            }),
        )
        self.db.add(ao3)
        self.db.commit()
        rate_limiter.configure_source("ao3", json.loads(ao3.config))
        self.assertTrue(rate_limiter.is_in_error_state("ao3"))
        self.assertEqual(rate_limiter.get_effective_limits("ao3")["rate_limit_requests_per_minute"], 3)

        res = self.client.post("/api/sources/ao3/reset-rate-limit")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["rate_limit"]["in_error_state"])
        self.assertFalse(body["rate_limit"]["is_adapted"])
        self.assertEqual(body["rate_limit"]["rate_limit_requests_per_minute"], 10)

        # Cookies preserved while _adaptive cleared
        self.db.expire_all()
        updated = self.db.query(Source).filter(Source.key == "ao3").first()
        saved_cfg = json.loads(updated.config)
        self.assertEqual(saved_cfg["cookies"], "_session_id=keepme")
        self.assertNotIn("_adaptive", saved_cfg)

    def test_lookup_returns_http_429_with_retry_after_on_rate_limit(self):
        with patch("scrollarr.app.story_manager") as mock_sm:
            mock_sm.lookup_metadata.side_effect = RateLimitError("ao3", retry_after=75)
            res = self.client.post(
                "/api/lookup",
                json={"url": "https://archiveofourown.org/works/17096885/chapters/40206899"},
            )

        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.headers.get("Retry-After"), "75")
        self.assertIn("ao3", res.json()["detail"])

    def test_toggle_story_monitoring(self):
        story = Story(
            title="Test Story",
            author="Author",
            source_url="https://archiveofourown.org/works/42",
            is_monitored=True,
            status="Monitoring",
        )
        self.db.add(story)
        self.db.commit()

        res = self.client.post(f"/api/story/{story.id}/toggle-monitoring")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["is_monitored"])
        self.assertEqual(res.json()["status"], "Paused")

        res2 = self.client.post(f"/api/story/{story.id}/toggle-monitoring")
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()["is_monitored"])
        self.assertEqual(res2.json()["status"], "Monitoring")


if __name__ == "__main__":
    unittest.main()
