import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch, mock_open

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from scrollarr.database import Base, Story, Chapter, Source
from scrollarr.job_manager import JobManager
from scrollarr.polite_requester import PoliteRequester
from scrollarr.rate_limiter import (
    SourceRateLimiter,
    RateLimitError,
    SourceInErrorStateError,
    DuplicateQueueItemError,
    PRIORITY_INTERACTIVE,
    PRIORITY_DOWNLOAD,
    PRIORITY_POLLING,
    parse_retry_after,
    resolve_source_key,
    rate_limiter,
)
from scrollarr.sources.ao3 import AO3Source
from scrollarr.story_manager import get_story_polling_policy


class TestSourceRateLimiter(unittest.TestCase):
    def setUp(self):
        self.limiter = SourceRateLimiter()

    def test_builtin_ao3_defaults_and_overrides(self):
        ao3_limits = self.limiter.get_effective_limits("ao3")
        self.assertEqual(ao3_limits["rate_limit_requests_per_minute"], 6)
        self.assertEqual(ao3_limits["rate_limit_min_interval_seconds"], 8.0)
        self.assertEqual(ao3_limits["max_polls_per_cycle"], 8)
        self.assertEqual(ao3_limits["max_downloads_per_cycle"], 5)

        # Override AO3 config
        self.limiter.configure_source(
            "ao3",
            {
                "rate_limit_requests_per_minute": 4,
                "rate_limit_min_interval_seconds": 10.0,
                "max_polls_per_cycle": 5,
                "max_downloads_per_cycle": 4,
            },
        )
        updated = self.limiter.get_effective_limits("ao3")
        self.assertEqual(updated["rate_limit_requests_per_minute"], 4)
        self.assertEqual(updated["rate_limit_min_interval_seconds"], 10.0)
        self.assertEqual(updated["max_polls_per_cycle"], 5)
        self.assertEqual(updated["max_downloads_per_cycle"], 4)

        # Clearing config reverts to built-in defaults
        self.limiter.configure_source("ao3", None)
        reverted = self.limiter.get_effective_limits("ao3")
        self.assertEqual(reverted["rate_limit_requests_per_minute"], 6)

    def test_resolve_source_key_from_url(self):
        self.assertEqual(
            resolve_source_key(None, "https://archiveofourown.org/works/17096885/chapters/40206899"),
            "ao3",
        )
        self.assertEqual(
            resolve_source_key(None, "https://www.royalroad.com/fiction/12345"),
            "royalroad",
        )
        self.assertEqual(resolve_source_key("ao3", "https://example.com"), "ao3")

    def test_parse_retry_after(self):
        self.assertEqual(parse_retry_after("120"), 120.0)
        self.assertEqual(parse_retry_after(" 45 "), 45.0)
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("invalid"))

    def test_cooldown_blocks_background_immediately_and_long_interactive(self):
        cooldown = self.limiter.record_rate_limit("ao3", retry_after=120)
        self.assertGreater(cooldown, 100)
        self.assertGreater(self.limiter.is_in_cooldown("ao3"), 100)

        with self.limiter.polling_context():
            with self.assertRaises(RateLimitError) as ctx:
                self.limiter.acquire("ao3")
            self.assertEqual(ctx.exception.source_key, "ao3")

        with self.limiter.interactive_context():
            with self.assertRaises(RateLimitError):
                self.limiter.acquire("ao3")

    def test_adaptive_aimd_throttling_error_state_and_recovery(self):
        persisted = []
        errors = []
        self.limiter.set_callbacks(
            on_persist=lambda k, data: persisted.append((k, data)),
            on_error_state=lambda k, reason, st: errors.append((k, reason, st)),
        )

        # 1st 429: AO3 tightens from 6 req/min, 8.0s -> 4 req/min, 12.0s
        self.limiter.record_rate_limit("ao3", retry_after=60)
        st1 = self.limiter.get_status("ao3")
        self.assertTrue(st1["is_adapted"])
        self.assertFalse(st1["in_error_state"])
        self.assertEqual(st1["rate_limit_requests_per_minute"], 4)
        self.assertEqual(st1["rate_limit_min_interval_seconds"], 12.0)
        # Background hold-off is much longer than user cooldown (at least 300s)
        self.assertGreaterEqual(st1["background_cooldown_remaining_seconds"], 295.0)
        self.assertLessEqual(st1["cooldown_remaining_seconds"], 65.0)
        self.assertEqual(len(errors), 0)
        self.assertGreaterEqual(len(persisted), 1)

        # 2nd 429: tightens further (4 -> 2 req/min, 12.0s -> 18.0s)
        self.limiter.record_rate_limit("ao3", retry_after=60)
        st2 = self.limiter.get_status("ao3")
        self.assertEqual(st2["rate_limit_requests_per_minute"], 2)
        self.assertGreater(st2["rate_limit_min_interval_seconds"], 12.0)
        self.assertFalse(st2["in_error_state"])

        # 3rd consecutive 429 hits default streak threshold (3) -> Error State + alert callback ONCE
        self.limiter.record_rate_limit("ao3", retry_after=60)
        st3 = self.limiter.get_status("ao3")
        self.assertTrue(st3["in_error_state"])
        self.assertEqual(len(errors), 1)

        # Background polling immediately gets SourceInErrorStateError
        with self.limiter.polling_context():
            with self.assertRaises(SourceInErrorStateError):
                self.limiter.acquire("ao3")

        # Manual / interactive success clears error state
        self.limiter.record_success("ao3")
        self.assertFalse(self.limiter.is_in_error_state("ao3"))

        # Sustained clean successes after quiet window gradually recover adapted RPM
        state = self.limiter._get_state("ao3")
        state.last_429_mono = time.monotonic() - (self.limiter.RECOVERY_QUIET_SECONDS + 10)
        prev_rpm = self.limiter.get_effective_limits("ao3")["rate_limit_requests_per_minute"]
        for _ in range(self.limiter.RECOVERY_SUCCESS_THRESHOLD):
            self.limiter.record_success("ao3")
        new_rpm = self.limiter.get_effective_limits("ao3")["rate_limit_requests_per_minute"]
        self.assertEqual(new_rpm, prev_rpm + 1)

        # Explicit reset restores full configured defaults
        self.limiter.reset_adaptive("ao3")
        st_reset = self.limiter.get_status("ao3")
        self.assertFalse(st_reset["is_adapted"])
        self.assertEqual(st_reset["rate_limit_requests_per_minute"], 6)
        self.assertEqual(st_reset["rate_limit_min_interval_seconds"], 8.0)

    def test_interactive_frees_before_background_and_holds_background_off(self):
        self.limiter.configure_source(
            "ao3", {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0}
        )
        self.limiter.record_rate_limit("ao3", retry_after=60)
        state = self.limiter._get_state("ao3")
        # Simulate interactive cooldown expiring while background hold-off is still active
        state.blocked_until = time.monotonic() - 1.0

        # Background is STILL held off!
        self.assertGreater(self.limiter.is_background_in_cooldown("ao3"), 200.0)
        with self.limiter.polling_context():
            with self.assertRaises(RateLimitError):
                self.limiter.acquire("ao3")

        # Interactive succeeds cleanly!
        with self.limiter.interactive_context():
            self.limiter.acquire("ao3")

        # Even on a fresh source, an interactive request holds background off for 60s
        self.limiter.configure_source(
            "fresh", {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0}
        )
        with self.limiter.interactive_context():
            self.limiter.acquire("fresh")
        self.assertGreater(self.limiter.is_background_in_cooldown("fresh"), 50.0)

    def test_priority_queue_ordering_interactive_before_download_before_polling(self):
        # Use a short 0.15s min_interval and disable post-interactive bg hold-off
        # so all 3 queued priorities drain in strict order in < 1s.
        self.limiter.INTERACTIVE_BACKGROUND_HOLD_SECONDS = 0.0
        self.limiter.configure_source(
            "testsrc",
            {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.15},
        )
        # Occupy the first slot so subsequent arrivals must wait in the priority queue
        self.limiter.acquire("testsrc", priority=PRIORITY_POLLING)

        order = []
        order_lock = threading.Lock()

        def worker(label, prio):
            self.limiter.acquire("testsrc", priority=prio, dedup_key=f"item:{label}")
            with order_lock:
                order.append(label)
            self.limiter.release("testsrc", f"item:{label}")

        # Enqueue lowest priority first, then medium, then highest while spacing timer is active
        t_poll = threading.Thread(target=worker, args=("polling", PRIORITY_POLLING))
        t_dl = threading.Thread(target=worker, args=("download", PRIORITY_DOWNLOAD))
        t_ui = threading.Thread(target=worker, args=("interactive", PRIORITY_INTERACTIVE))

        t_poll.start()
        time.sleep(0.02)
        t_dl.start()
        time.sleep(0.02)
        t_ui.start()

        for t in (t_poll, t_dl, t_ui):
            t.join(timeout=5.0)

        self.assertEqual(order, ["interactive", "download", "polling"])

    def test_queue_deduplication_rejects_duplicate_background_in_flight_or_queued(self):
        self.limiter.configure_source(
            "testsrc",
            {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0},
        )
        # Acquire and hold in-flight
        self.limiter.acquire("testsrc", priority=PRIORITY_POLLING, dedup_key="https://ao3/works/1")
        self.assertTrue(self.limiter.is_queued_or_in_flight("testsrc", "https://ao3/works/1"))

        # Duplicate background request raises DuplicateQueueItemError
        with self.assertRaises(DuplicateQueueItemError):
            self.limiter.acquire("testsrc", priority=PRIORITY_POLLING, dedup_key="https://ao3/works/1")

        # Release allows future acquisition
        self.limiter.release("testsrc", "https://ao3/works/1")
        self.assertFalse(self.limiter.is_queued_or_in_flight("testsrc", "https://ao3/works/1"))
        self.limiter.acquire("testsrc", priority=PRIORITY_POLLING, dedup_key="https://ao3/works/1")
        self.limiter.release("testsrc", "https://ao3/works/1")

    def test_background_headroom_reserves_capacity_for_interactive(self):
        self.limiter.configure_source(
            "ao3",
            {"rate_limit_requests_per_minute": 5, "rate_limit_min_interval_seconds": 0.0},
        )
        with self.limiter.polling_context():
            for _ in range(4):
                self.limiter.acquire("ao3")

        with self.limiter.polling_context():
            with self.assertRaises(RateLimitError):
                self.limiter.acquire("ao3", max_wait=0.05)

        with self.limiter.interactive_context():
            slept = self.limiter.acquire("ao3", max_wait=0.05)
            self.assertEqual(slept, 0.0)


class TestPoliteRequesterRateLimiting(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()

    def tearDown(self):
        rate_limiter.reset()

    @patch("time.sleep")
    @patch("requests.Session.get")
    def test_429_triggers_shared_cooldown_across_instances(self, mock_get, mock_sleep):
        mock_429 = MagicMock()
        mock_429.status_code = 429
        mock_429.headers = {"Retry-After": "90"}
        mock_get.return_value = mock_429

        req1 = PoliteRequester(delay_range=(0, 0), source_key="ao3")
        req2 = PoliteRequester(delay_range=(0, 0), source_key="ao3")

        with self.assertRaises(RateLimitError) as ctx:
            req1.get("https://archiveofourown.org/works/123")
        self.assertEqual(ctx.exception.source_key, "ao3")
        self.assertGreaterEqual(ctx.exception.retry_after, 85)

        mock_get.reset_mock()
        with rate_limiter.polling_context():
            with self.assertRaises(RateLimitError):
                req2.get("https://archiveofourown.org/works/456")
        mock_get.assert_not_called()

    def test_urllib3_retry_does_not_blindly_retry_429(self):
        req = PoliteRequester(delay_range=(0, 0), source_key="ao3")
        adapter = req.session.get_adapter("https://archiveofourown.org")
        self.assertNotIn(429, adapter.max_retries.status_forcelist)


class TestAdaptivePollingPolicy(unittest.TestCase):
    def _mock_cfg(self, overrides=None):
        defaults = {
            "update_interval_hours": 1,
            "completed_check_interval_hours": 168,
            "stale_after_days": 30,
            "stale_check_interval_hours": 48,
            "dormant_after_days": 180,
            "dormant_check_interval_hours": 168,
        }
        if overrides:
            defaults.update(overrides)
        return lambda key, default=None: defaults.get(key, default)

    def test_completed_story_polled_weekly_by_default_and_skippable_when_zero(self):
        now = datetime(2026, 6, 1, 12, 0, 0)
        story = Story(
            title="Done Fic",
            author="Author",
            source_url="https://archiveofourown.org/works/1",
            is_monitored=True,
            publication_status="Completed",
            last_checked=now - timedelta(days=3),
        )

        # Default 168h (weekly): 3 days since check -> not due
        with patch("scrollarr.story_manager.config_manager.get", side_effect=self._mock_cfg()):
            policy = get_story_polling_policy(story, now=now)
            self.assertFalse(policy["should_check"])
            self.assertEqual(policy["tier"], "completed")
            self.assertEqual(policy["interval_hours"], 168.0)

            # 8 days since check -> due!
            story.last_checked = now - timedelta(days=8)
            policy_due = get_story_polling_policy(story, now=now)
            self.assertTrue(policy_due["should_check"])

        # Setting completed_check_interval_hours = 0 disables completed auto-polling
        with patch(
            "scrollarr.story_manager.config_manager.get",
            side_effect=self._mock_cfg({"completed_check_interval_hours": 0}),
        ):
            policy_off = get_story_polling_policy(story, now=now)
            self.assertFalse(policy_off["should_check"])
            self.assertEqual(policy_off["interval_hours"], 0.0)

    def test_stale_hiatus_and_dormant_stories_use_chapter_published_date(self):
        now = datetime(2026, 6, 1, 12, 0, 0)
        story = Story(
            title="Slow Fic",
            author="Author",
            source_url="https://archiveofourown.org/works/2",
            is_monitored=True,
            publication_status="Ongoing",
            last_updated=now,
            last_checked=now - timedelta(hours=24),
        )
        latest_chap_stale = now - timedelta(days=45)

        with patch("scrollarr.story_manager.config_manager.get", side_effect=self._mock_cfg()):
            # Stale default is now 48h (~3x/week): 24h since check -> not due
            policy = get_story_polling_policy(story, latest_chapter_date=latest_chap_stale, now=now)
            self.assertEqual(policy["tier"], "stale")
            self.assertEqual(policy["interval_hours"], 48.0)
            self.assertFalse(policy["should_check"])

            # After 50h -> due
            story.last_checked = now - timedelta(hours=50)
            self.assertTrue(get_story_polling_policy(story, latest_chapter_date=latest_chap_stale, now=now)["should_check"])

            # Dormant (>180 days): 168h (weekly)
            latest_chap_dormant = now - timedelta(days=250)
            story.last_checked = now - timedelta(days=3)
            policy_dormant = get_story_polling_policy(story, latest_chapter_date=latest_chap_dormant, now=now)
            self.assertEqual(policy_dormant["tier"], "dormant")
            self.assertEqual(policy_dormant["interval_hours"], 168.0)
            self.assertFalse(policy_dormant["should_check"])


class TestJobManagerPollingRotationBurstsAndHealth(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

        self.session_mock = MagicMock(wraps=self.session)
        self.session_mock.close = MagicMock()
        self.session_patcher = patch("scrollarr.job_manager.SessionLocal", return_value=self.session_mock)
        self.session_patcher.start()

        self.db_session_patcher = patch("scrollarr.database.SessionLocal", return_value=self.session_mock)
        self.db_session_patcher.start()

        self.init_db_patcher = patch("scrollarr.job_manager.init_db")
        self.init_db_patcher.start()

        self.scheduler_patcher = patch("scrollarr.job_manager.BackgroundScheduler")
        self.scheduler_patcher.start()

        self.notif_patcher = patch("scrollarr.job_manager.NotificationManager")
        self.mock_notif = self.notif_patcher.start().return_value

    def tearDown(self):
        self.session_patcher.stop()
        self.db_session_patcher.stop()
        self.init_db_patcher.stop()
        self.scheduler_patcher.stop()
        self.notif_patcher.stop()
        self.session.close()
        Base.metadata.drop_all(self.engine)
        rate_limiter.reset()

    @patch("scrollarr.job_manager.StoryManager")
    def test_check_for_updates_caps_interleaves_and_rotates_429_story_to_back(self, MockSM):
        rate_limiter.configure_source(
            "ao3",
            {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0, "max_polls_per_cycle": 2},
        )
        rate_limiter.configure_source(
            "royalroad",
            {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0, "max_polls_per_cycle": 0},
        )

        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value
        jm.story_manager.source_manager.get_provider_for_url.return_value = None

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # Completed story checked 2 days ago -> skipped (weekly default)
        s_done = Story(
            title="AO3 Completed Recent",
            author="A",
            source_url="https://archiveofourown.org/works/10",
            provider_name="ao3",
            is_monitored=True,
            publication_status="Completed",
            last_checked=now - timedelta(days=2),
        )
        s_ao3_1 = Story(
            title="AO3 Oldest",
            author="A",
            source_url="https://archiveofourown.org/works/11",
            provider_name="ao3",
            is_monitored=True,
            publication_status="Ongoing",
            last_checked=now - timedelta(hours=10),
        )
        s_ao3_2 = Story(
            title="AO3 Middle",
            author="A",
            source_url="https://archiveofourown.org/works/12",
            provider_name="ao3",
            is_monitored=True,
            publication_status="Ongoing",
            last_checked=now - timedelta(hours=5),
        )
        s_rr = Story(
            title="RR Active",
            author="B",
            source_url="https://www.royalroad.com/fiction/99",
            provider_name="royalroad",
            is_monitored=True,
            publication_status="Ongoing",
            last_checked=now - timedelta(hours=3),
        )
        self.session.add_all([s_done, s_ao3_1, s_ao3_2, s_rr])
        self.session.commit()
        old_checked = s_ao3_1.last_checked

        def side_effect(story_id):
            if story_id == s_ao3_1.id:
                raise RateLimitError("ao3", retry_after=120)
            return 0

        jm.story_manager.check_story_updates.side_effect = side_effect
        jm.check_for_updates()

        called_ids = [call.args[0] for call in jm.story_manager.check_story_updates.call_args_list]
        self.assertNotIn(s_done.id, called_ids)
        self.assertIn(s_ao3_1.id, called_ids)
        self.assertNotIn(s_ao3_2.id, called_ids)  # Deferred after 429
        self.assertIn(s_rr.id, called_ids)        # RoyalRoad still ran

        # Verify s_ao3_1 had its last_checked bumped so it rotates to back of queue!
        self.session.expire_all()
        refreshed_ao3_1 = self.session.query(Story).filter(Story.id == s_ao3_1.id).first()
        refreshed_ao3_2 = self.session.query(Story).filter(Story.id == s_ao3_2.id).first()
        self.assertGreater(refreshed_ao3_1.last_checked, old_checked)
        # s_ao3_2 was never attempted, so it stays older and will be picked FIRST next cycle!
        self.assertLess(refreshed_ao3_2.last_checked, refreshed_ao3_1.last_checked)

    @patch("scrollarr.ebook_builder.EbookBuilder")
    @patch("scrollarr.job_manager.StoryManager")
    @patch("builtins.open", new_callable=mock_open)
    @patch("os.makedirs")
    @patch("time.sleep")
    def test_new_story_download_burst_batched_across_cycles_and_compiles_full_story(
        self, mock_sleep, mock_makedirs, mock_file, MockSM, MockEbookBuilder
    ):
        # Cap AO3 to 3 downloads per cycle so a newly added 5-chapter story downloads in 2 batches
        rate_limiter.configure_source(
            "ao3",
            {
                "rate_limit_requests_per_minute": 100,
                "rate_limit_min_interval_seconds": 0.0,
                "max_downloads_per_cycle": 3,
            },
        )
        MockEbookBuilder.return_value.compile_full_story.return_value = "full.epub"

        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value

        story = Story(
            title="New Long AO3 Fic",
            author="A",
            source_url="https://archiveofourown.org/works/500",
            provider_name="ao3",
            is_monitored=True,
        )
        self.session.add(story)
        self.session.commit()

        for i in range(1, 6):
            self.session.add(
                Chapter(
                    title=f"Ch {i}",
                    source_url=f"https://archiveofourown.org/works/500/chapters/{i}",
                    story_id=story.id,
                    index=i,
                    status="pending",
                )
            )
        self.session.commit()

        ao3_provider = MagicMock()
        ao3_provider.get_chapter_content.return_value = "<p>Chapter text</p>"
        jm.story_manager.source_manager.get_provider_by_key.return_value = ao3_provider
        jm.story_manager._process_chapter_images.side_effect = lambda content, *args, **kwargs: content

        # Cycle 1: downloads 3 chapters, leaves 2 pending, does NOT compile yet
        jm.process_download_queue()
        dl_count_1 = self.session.query(Chapter).filter(Chapter.story_id == story.id, Chapter.status == "downloaded").count()
        self.assertEqual(dl_count_1, 3)
        MockEbookBuilder.return_value.compile_full_story.assert_not_called()

        # Cycle 2: downloads remaining 2 chapters and compiles FULL story (all 5 tracked across cycles!)
        jm.process_download_queue()
        dl_count_2 = self.session.query(Chapter).filter(Chapter.story_id == story.id, Chapter.status == "downloaded").count()
        self.assertEqual(dl_count_2, 5)
        MockEbookBuilder.return_value.compile_full_story.assert_called_once_with(story.id)

    @patch("scrollarr.ebook_builder.EbookBuilder")
    @patch("scrollarr.job_manager.StoryManager")
    @patch("builtins.open", new_callable=mock_open)
    @patch("os.makedirs")
    @patch("time.sleep")
    def test_download_queue_defers_rate_limited_source_without_marking_failed(
        self, mock_sleep, mock_makedirs, mock_file, MockSM, MockEbookBuilder
    ):
        rate_limiter.configure_source(
            "ao3", {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0}
        )
        rate_limiter.configure_source(
            "royalroad", {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0}
        )
        MockEbookBuilder.return_value.compile_full_story.return_value = "dummy.epub"

        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value

        s_ao3 = Story(title="AO3 Story", author="A", source_url="https://archiveofourown.org/works/1", provider_name="ao3", is_monitored=True)
        s_rr = Story(title="RR Story", author="B", source_url="https://www.royalroad.com/fiction/1", provider_name="royalroad", is_monitored=True)
        self.session.add_all([s_ao3, s_rr])
        self.session.commit()

        ch_ao3 = Chapter(title="AO3 Ch1", source_url="https://archiveofourown.org/works/1/chapters/1", story_id=s_ao3.id, status="pending")
        ch_rr = Chapter(title="RR Ch1", source_url="https://www.royalroad.com/fiction/1/chapter/1", story_id=s_rr.id, status="pending")
        self.session.add_all([ch_ao3, ch_rr])
        self.session.commit()

        ao3_provider = MagicMock()
        ao3_provider.get_chapter_content.side_effect = RateLimitError("ao3", retry_after=120)

        rr_provider = MagicMock()
        rr_provider.get_chapter_content.return_value = "<p>RR Content</p>"

        jm.story_manager.source_manager.get_provider_by_key.side_effect = (
            lambda key: ao3_provider if key == "ao3" else rr_provider
        )
        jm.story_manager._process_chapter_images.side_effect = lambda content, *args, **kwargs: content

        jm.process_download_queue()

        refreshed_ao3 = self.session.query(Chapter).filter(Chapter.id == ch_ao3.id).first()
        self.assertEqual(refreshed_ao3.status, "pending")
        self.assertFalse(refreshed_ao3.is_downloaded)

        refreshed_rr = self.session.query(Chapter).filter(Chapter.id == ch_rr.id).first()
        self.assertEqual(refreshed_rr.status, "downloaded")

        failure_calls = [
            c for c in self.mock_notif.dispatch.call_args_list if c.args and c.args[0] == "on_failure"
        ]
        self.assertEqual(len(failure_calls), 0)

    @patch("scrollarr.job_manager.StoryManager")
    def test_daily_queue_health_check_boosts_clean_backlog_and_alerts_on_rate_limited_backlog(self, MockSM):
        jm = JobManager()
        jm.story_manager = MockSM.return_value
        jm.story_manager.source_manager.get_provider_for_url.return_value = None

        self.session.add(Source(name="Archive of Our Own", key="ao3", is_enabled=True))
        self.session.add(Source(name="Royal Road", key="royalroad", is_enabled=True))

        # AO3 has a clean backlog (60 pending chapters, no recent 429s) -> should auto-boost downloads/cycle
        s_ao3 = Story(title="AO3 Backlog", author="A", source_url="https://archiveofourown.org/works/77", provider_name="ao3", is_monitored=True)
        # RoyalRoad has a backlog AND is in error state -> should NOT boost, should send alert!
        s_rr = Story(title="RR Blocked", author="B", source_url="https://www.royalroad.com/fiction/77", provider_name="royalroad", is_monitored=True)
        self.session.add_all([s_ao3, s_rr])
        self.session.commit()

        for i in range(55):
            self.session.add(Chapter(title=f"A{i}", source_url=f"https://archiveofourown.org/works/77/chapters/{i}", story_id=s_ao3.id, status="pending"))
            self.session.add(Chapter(title=f"R{i}", source_url=f"https://www.royalroad.com/fiction/77/chapter/{i}", story_id=s_rr.id, status="pending"))
        self.session.commit()

        # Put royalroad in error state via 3 consecutive 429s
        for _ in range(3):
            rate_limiter.record_rate_limit("royalroad", retry_after=60)

        ao3_before = rate_limiter.get_effective_limits("ao3")["max_downloads_per_cycle"]
        jm.check_queue_health()
        ao3_after = rate_limiter.get_effective_limits("ao3")["max_downloads_per_cycle"]

        # Clean AO3 backlog boosted throughput upward
        self.assertGreater(ao3_after, ao3_before)

        # Rate-limited RoyalRoad dispatched an on_source_error notification
        alert_calls = [
            c for c in self.mock_notif.dispatch.call_args_list if c.args and c.args[0] == "on_source_error"
        ]
        self.assertEqual(len(alert_calls), 1)
        self.assertEqual(alert_calls[0].args[1]["source_key"], "royalroad")


class TestAO3OptimizationsAndFullWorkSplit(unittest.TestCase):
    def test_single_chapter_reuses_provided_metadata_without_extra_request(self):
        ao3 = AO3Source()
        ao3.requester.get = MagicMock(return_value=MagicMock(text="<html><body></body></html>"))

        chapters = ao3.get_chapter_list(
            "https://archiveofourown.org/works/999",
            metadata={"title": "Oneshot Title"},
        )
        self.assertEqual(len(chapters), 1)
        self.assertEqual(chapters[0]["title"], "Oneshot Title")
        ao3.requester.get.assert_called_once()

    def test_normalize_story_url_canonicalizes_chapter_urls(self):
        ao3 = AO3Source()
        self.assertEqual(
            ao3.normalize_story_url("https://archiveofourown.org/works/17096885/chapters/40206899?view_adult=true"),
            "https://archiveofourown.org/works/17096885",
        )

    def test_get_metadata_extracts_chapter_count(self):
        ao3 = AO3Source()
        html = """
        <html><body>
            <h2 class="title heading">Test</h2>
            <h3 class="byline heading"><a>Author</a></h3>
            <dd class="chapters">14/?</dd>
        </body></html>
        """
        ao3.requester.get = MagicMock(return_value=MagicMock(text=html))
        meta = ao3.get_metadata("https://archiveofourown.org/works/123/chapters/999")
        self.assertEqual(meta["chapter_count"], 14)
        self.assertEqual(meta["publication_status"], "Ongoing")
        # Requested canonical work URL
        ao3.requester.get.assert_called_once_with("https://archiveofourown.org/works/123")

    def test_full_work_download_splits_into_individual_chapters_in_one_request(self):
        ao3 = AO3Source()
        full_work_html = """
        <html><body>
          <div id="chapters">
            <div class="chapter" id="chapter-1">
              <div class="chapter preface group">
                <h3 class="title"><a href="/works/123/chapters/101">Chapter 1</a>: Beginning</h3>
              </div>
              <div class="userstuff module">
                <h3 class="landmark heading">Chapter Text</h3>
                <p>First chapter body.</p>
              </div>
            </div>
            <div class="chapter" id="chapter-2">
              <div class="chapter preface group">
                <h3 class="title"><a href="/works/123/chapters/102">Chapter 2</a>: Middle</h3>
              </div>
              <div class="userstuff module">
                <h3 class="landmark heading">Chapter Text</h3>
                <p>Second chapter body.</p>
              </div>
            </div>
          </div>
        </body></html>
        """
        ao3.requester.get = MagicMock(return_value=MagicMock(text=full_work_html))

        requested = [
            {"url": "https://archiveofourown.org/works/123/chapters/101", "index": 1},
            {"url": "https://archiveofourown.org/works/123/chapters/102", "index": 2},
        ]
        result = ao3.get_batch_chapter_contents("https://archiveofourown.org/works/123", requested)

        ao3.requester.get.assert_called_once_with("https://archiveofourown.org/works/123?view_full_work=true")
        self.assertIsInstance(result, dict)
        self.assertEqual(len(result), 2)
        self.assertIn("First chapter body.", result["https://archiveofourown.org/works/123/chapters/101"])
        self.assertNotIn("Chapter Text", result["https://archiveofourown.org/works/123/chapters/101"])
        self.assertIn("Second chapter body.", result["https://archiveofourown.org/works/123/chapters/102"])


class TestStoryManagerOptimizations(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

        self.session_mock = MagicMock(wraps=self.session)
        self.session_mock.close = MagicMock()
        self.sm_sess_patch = patch("scrollarr.story_manager.SessionLocal", return_value=self.session_mock)
        self.sm_sess_patch.start()
        self.init_patch = patch("scrollarr.story_manager.init_db")
        self.init_patch.start()
        self.reload_patch = patch("scrollarr.story_manager.StoryManager.reload_providers")
        self.reload_patch.start()

        from scrollarr.story_manager import StoryManager
        self.sm = StoryManager()
        self.sm.save_metadata = MagicMock()
        self.sm.notification_manager = MagicMock()

    def tearDown(self):
        self.sm_sess_patch.stop()
        self.init_patch.stop()
        self.reload_patch.stop()
        self.session.close()
        Base.metadata.drop_all(self.engine)
        rate_limiter.reset()

    def test_lookup_caches_metadata_canonicalizes_url_and_saves_provider_key(self):
        mock_provider = MagicMock()
        mock_provider.key = "ao3"
        mock_provider.identify.return_value = True
        mock_provider.normalize_story_url.return_value = "https://archiveofourown.org/works/777"
        mock_provider.normalize_chapter_url.side_effect = lambda u: u
        mock_provider.get_metadata.return_value = {
            "title": "Cached AO3 Fic",
            "author": "Writer",
            "publication_status": "Ongoing",
            "chapter_count": 2,
        }
        mock_provider.get_chapter_list.return_value = [
            {"title": "Ch 1", "url": "https://archiveofourown.org/works/777/chapters/1", "published_date": datetime(2026, 5, 1)},
            {"title": "Ch 2", "url": "https://archiveofourown.org/works/777/chapters/2", "published_date": datetime(2026, 5, 10)},
        ]
        self.sm.source_manager.providers = [mock_provider]

        # 1. Lookup fetches metadata once
        meta = self.sm.lookup_metadata("https://archiveofourown.org/works/777/chapters/1")
        self.assertEqual(meta["title"], "Cached AO3 Fic")
        self.assertEqual(mock_provider.get_metadata.call_count, 1)

        # 2. Immediate add_story reuses cached metadata (no 2nd get_metadata call!),
        # stores canonical work URL and provider_name='ao3'
        story_id = self.sm.add_story("https://archiveofourown.org/works/777/chapters/1")
        self.assertEqual(mock_provider.get_metadata.call_count, 1)

        story = self.session.query(Story).filter(Story.id == story_id).first()
        self.assertEqual(story.source_url, "https://archiveofourown.org/works/777")
        self.assertEqual(story.provider_name, "ao3")

        # 3. Routine check_story_updates (force=False) skips get_chapter_list when chapter_count matches
        mock_provider.get_chapter_list.reset_mock()
        new_count = self.sm.check_story_updates(story_id, force=False)
        self.assertEqual(new_count, 0)
        mock_provider.get_chapter_list.assert_not_called()

        # 4. Manual check_story_updates (force=True) still fetches chapter list
        self.sm.check_story_updates(story_id, force=True)
        mock_provider.get_chapter_list.assert_called_once()

    def test_verify_story_content_uses_download_priority_and_defers_on_429(self):
        observed_priorities = []

        mock_provider = MagicMock()
        mock_provider.key = "ao3"
        mock_provider.identify.return_value = True

        def fake_get_content(url):
            observed_priorities.append(rate_limiter.get_current_priority())
            raise RateLimitError("ao3", retry_after=90)

        mock_provider.get_chapter_content.side_effect = fake_get_content
        self.sm.source_manager.providers = [mock_provider]

        story = Story(title="Verify Test", author="A", source_url="https://archiveofourown.org/works/88", provider_name="ao3")
        self.session.add(story)
        self.session.commit()
        for i in range(1, 4):
            self.session.add(Chapter(title=f"Ch {i}", source_url=f"https://archiveofourown.org/works/88/chapters/{i}", story_id=story.id, status="downloaded", is_downloaded=True))
        self.session.commit()

        stats = self.sm.verify_story_content(story.id)
        self.assertEqual(observed_priorities, [PRIORITY_DOWNLOAD])
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["deferred"], 3)


class TestDisabledSourcesAndBatchDownloadJob(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

        self.session_mock = MagicMock(wraps=self.session)
        self.session_mock.close = MagicMock()
        self.session_patcher = patch("scrollarr.job_manager.SessionLocal", return_value=self.session_mock)
        self.session_patcher.start()
        self.db_session_patcher = patch("scrollarr.database.SessionLocal", return_value=self.session_mock)
        self.db_session_patcher.start()
        self.init_patch = patch("scrollarr.job_manager.init_db")
        self.init_patch.start()
        self.sched_patch = patch("scrollarr.job_manager.BackgroundScheduler")
        self.sched_patch.start()
        self.notif_patch = patch("scrollarr.job_manager.NotificationManager")
        self.notif_patch.start()

    def tearDown(self):
        self.session_patcher.stop()
        self.db_session_patcher.stop()
        self.init_patch.stop()
        self.sched_patch.stop()
        self.notif_patch.stop()
        self.session.close()
        Base.metadata.drop_all(self.engine)
        rate_limiter.reset()

    @patch("scrollarr.job_manager.StoryManager")
    def test_disabled_source_skipped_during_polling_and_downloads(self, MockSM):
        self.session.add(Source(name="Archive of Our Own", key="ao3", is_enabled=False))
        story = Story(title="AO3 Disabled", author="A", source_url="https://archiveofourown.org/works/404", provider_name="ao3", is_monitored=True)
        self.session.add(story)
        self.session.commit()
        self.session.add(Chapter(title="Ch 1", source_url="https://archiveofourown.org/works/404/chapters/1", story_id=story.id, status="pending"))
        self.session.commit()

        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value

        jm.check_for_updates()
        jm.story_manager.check_story_updates.assert_not_called()

        jm.process_download_queue()
        ch = self.session.query(Chapter).filter(Chapter.story_id == story.id).first()
        self.assertEqual(ch.status, "pending")

    @patch("scrollarr.ebook_builder.EbookBuilder")
    @patch("scrollarr.job_manager.StoryManager")
    @patch("builtins.open", new_callable=mock_open)
    @patch("os.makedirs")
    def test_download_queue_uses_batch_full_work_split_when_supported(
        self, mock_makedirs, mock_file, MockSM, MockEbookBuilder
    ):
        MockEbookBuilder.return_value.compile_full_story.return_value = "split_full.epub"
        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value

        story = Story(title="AO3 Multi", author="A", source_url="https://archiveofourown.org/works/222", provider_name="ao3", is_monitored=True)
        self.session.add(story)
        self.session.commit()
        c1 = Chapter(title="Ch 1", source_url="https://archiveofourown.org/works/222/chapters/1", story_id=story.id, index=1, status="pending")
        c2 = Chapter(title="Ch 2", source_url="https://archiveofourown.org/works/222/chapters/2", story_id=story.id, index=2, status="pending")
        self.session.add_all([c1, c2])
        self.session.commit()

        ao3_provider = MagicMock()
        ao3_provider.get_batch_chapter_contents.return_value = {
            c1.source_url: "<p>Part 1</p>",
            c2.source_url: "<p>Part 2</p>",
        }
        jm.story_manager.source_manager.get_provider_by_key.return_value = ao3_provider
        jm.story_manager._process_chapter_images.side_effect = lambda content, *args, **kwargs: content

        jm.process_download_queue()

        # Fetched in ONE batch call, zero per-chapter calls, BOTH chapters saved individually!
        ao3_provider.get_batch_chapter_contents.assert_called_once()
        ao3_provider.get_chapter_content.assert_not_called()
        chapters = self.session.query(Chapter).filter(Chapter.story_id == story.id).all()
        self.assertTrue(all(c.status == "downloaded" and c.is_downloaded for c in chapters))
        MockEbookBuilder.return_value.compile_full_story.assert_called_once_with(story.id)

    @patch("scrollarr.job_manager.StoryManager")
    def test_queued_story_adds_deduplicate_and_run_at_interactive_priority_after_cooldown(self, MockSM):
        jm = JobManager()
        jm.story_manager = MockSM.return_value
        ao3_provider = MagicMock()
        ao3_provider.key = "ao3"
        jm.story_manager.source_manager.get_provider_for_url.return_value = ao3_provider
        jm.story_manager._safe_normalize_story_url.return_value = "https://archiveofourown.org/works/17096885"

        observed_prio = []
        def fake_add(url, profile_id=None, provider_key=None):
            observed_prio.append(rate_limiter.get_current_priority())
            return 42
        jm.story_manager.add_story.side_effect = fake_add

        # Put AO3 in cooldown first
        rate_limiter.record_rate_limit("ao3", retry_after=60)

        # Queue the story twice -> deduplicated
        q1 = jm.queue_story_add("https://archiveofourown.org/works/17096885/chapters/40206899", profile_id=1)
        q2 = jm.queue_story_add("https://archiveofourown.org/works/17096885", profile_id=1)
        self.assertFalse(q1["already_queued"])
        self.assertTrue(q2["already_queued"])

        # While interactive cooldown active, processing waits without calling add_story
        jm.process_queued_story_adds()
        jm.story_manager.add_story.assert_not_called()

        # Expire interactive cooldown (background hold-off STILL active) -> queued add runs at PRIORITY_INTERACTIVE!
        rate_limiter._get_state("ao3").blocked_until = time.monotonic() - 1.0
        jm.process_queued_story_adds()
        jm.story_manager.add_story.assert_called_once()
        self.assertEqual(observed_prio, [PRIORITY_INTERACTIVE])
        items = jm.get_queued_story_adds()
        self.assertEqual(items[0]["status"], "added")
        self.assertEqual(items[0]["story_id"], 42)

    @patch("scrollarr.job_manager.StoryManager")
    def test_royalroad_bot_check_detection_and_403_circuit_breaker(self, MockSM):
        from scrollarr.sources.royalroad import RoyalRoadSource

        rr = RoyalRoadSource()
        rr.requester.get = MagicMock(
            return_value=MagicMock(
                text="<html><head><title>One moment</title></head><body><h1>One moment — Royal Road is checking your connection</h1></body></html>"
            )
        )
        with self.assertRaises(RuntimeError) as ctx:
            rr.get_metadata("https://www.royalroad.com/fiction/60396/thresholder")
        self.assertIn("bot-check", str(ctx.exception).lower())

        # Circuit breaker: 3 RoyalRoad stories -> stops after 2 consecutive 403s
        jm = JobManager()
        jm.running = True
        jm.story_manager = MockSM.return_value
        jm.story_manager.source_manager.get_provider_for_url.return_value = None
        rate_limiter.configure_source("royalroad", {"rate_limit_requests_per_minute": 100, "rate_limit_min_interval_seconds": 0.0})

        stories = [
            Story(title=f"RR {i}", author="A", source_url=f"https://www.royalroad.com/fiction/{i}", provider_name="royalroad", is_monitored=True)
            for i in range(1, 4)
        ]
        self.session.add_all(stories)
        self.session.commit()

        jm.story_manager.check_story_updates.side_effect = Exception("403 Client Error: Forbidden")
        jm.check_for_updates()
        # Stopped after 2 consecutive 403s instead of hammering story #3
        self.assertEqual(jm.story_manager.check_story_updates.call_count, 2)


if __name__ == "__main__":
    unittest.main()
