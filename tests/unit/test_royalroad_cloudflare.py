import os
import sys
import unittest
from unittest.mock import patch

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scrollarr.polite_requester import PoliteRequester, is_challenge_response
from scrollarr.rate_limiter import (
    BUILTIN_SOURCE_DEFAULTS,
    ChallengeDetectedError,
    RateLimitError,
    rate_limiter,
)
from scrollarr.sources.royalroad import RoyalRoadSource, royalroad_challenge_detector

CF_CHALLENGE_HTML = (
    "<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
    "<body><h1>Verify you are human</h1></body></html>"
)
RR_INTERSTITIAL_HTML = (
    "<html><head><title>One moment</title></head>"
    "<body><h1>One moment - Royal Road is checking your connection</h1></body></html>"
)
REAL_CHAPTER_HTML = (
    "<html><head><title>Just a Moment - Some Story | Royal Road</title></head>"
    "<body><h1>Just a Moment</h1><div class=\"chapter-inner\"><p>Real prose.</p></div></body></html>"
)


def make_response(status=200, text="", headers=None, url="https://www.royalroad.com/fiction/1"):
    resp = requests.Response()
    resp.status_code = status
    resp._content = text.encode("utf-8")
    resp.encoding = "utf-8"
    resp.headers.update(headers or {})
    resp.url = url
    return resp


class TestChallengeDetection(unittest.TestCase):
    def test_cf_mitigated_header_is_challenge(self):
        self.assertTrue(is_challenge_response(make_response(403, "", {"cf-mitigated": "challenge"})))

    def test_503_with_marker_body_is_challenge(self):
        self.assertTrue(is_challenge_response(make_response(503, CF_CHALLENGE_HTML)))

    def test_plain_errors_and_success_are_not_challenges(self):
        self.assertFalse(is_challenge_response(make_response(503, "Service Unavailable")))
        self.assertFalse(is_challenge_response(make_response(200, CF_CHALLENGE_HTML)))

    def test_royalroad_detector_catches_200_interstitial(self):
        self.assertTrue(royalroad_challenge_detector(make_response(200, RR_INTERSTITIAL_HTML)))
        self.assertTrue(royalroad_challenge_detector(make_response(200, CF_CHALLENGE_HTML)))

    def test_royalroad_detector_ignores_real_content_with_marker_title(self):
        self.assertFalse(royalroad_challenge_detector(make_response(200, REAL_CHAPTER_HTML)))
        rss = '<?xml version="1.0"?><rss><channel><title>Just a moment</title></channel></rss>'
        self.assertFalse(royalroad_challenge_detector(make_response(200, rss)))


class TestRoyalRoadChallengeBackoff(unittest.TestCase):
    def setUp(self):
        rate_limiter.reset()
        # Remove spacing so tests don't sleep; adaptive tightening still applies.
        rate_limiter.configure_source(
            "royalroad", {"rate_limit_requests_per_minute": 1000, "rate_limit_min_interval_seconds": 0.0}
        )
        self.rr = RoyalRoadSource()
        self.rr.requester.delay_range = (0, 0)

    def tearDown(self):
        rate_limiter.reset()

    @patch("requests.Session.get")
    def test_challenge_triggers_cooldown_instead_of_success(self, mock_get):
        mock_get.return_value = make_response(403, CF_CHALLENGE_HTML, {"cf-mitigated": "challenge"})

        with self.assertRaises(ChallengeDetectedError) as ctx:
            self.rr.get_chapter_content("https://www.royalroad.com/fiction/1/s/chapter/2/c")

        err = ctx.exception
        self.assertIsInstance(err, RateLimitError)
        self.assertIsInstance(err, RuntimeError)
        self.assertIn("bot-check", str(err).lower())
        self.assertEqual(err.source_key, "royalroad")
        self.assertGreater(rate_limiter.is_in_cooldown("royalroad"), 0)
        self.assertGreater(rate_limiter.is_background_in_cooldown("royalroad"), 0)
        status = rate_limiter.get_status("royalroad")
        self.assertTrue(status["is_adapted"])
        self.assertLess(status["rate_limit_requests_per_minute"], 1000)

    @patch("requests.Session.get")
    def test_200_interstitials_build_a_streak(self, mock_get):
        mock_get.return_value = make_response(200, RR_INTERSTITIAL_HTML)
        url = "https://www.royalroad.com/fiction/1"

        with self.assertRaises(ChallengeDetectedError):
            self.rr.get_metadata(url)
        # Clear the cooldown to simulate time passing; the streak must persist.
        rate_limiter._get_state("royalroad").blocked_until = 0.0
        with self.assertRaises(ChallengeDetectedError):
            self.rr.get_metadata(url)

        self.assertEqual(rate_limiter.get_status("royalroad")["consecutive_429s"], 2)

    @patch("requests.Session.get")
    def test_cooldown_blocks_followup_background_requests(self, mock_get):
        mock_get.return_value = make_response(503, CF_CHALLENGE_HTML)
        with self.assertRaises(ChallengeDetectedError):
            self.rr.get_chapter_content("https://www.royalroad.com/fiction/1/s/chapter/2/c")

        mock_get.reset_mock()
        with rate_limiter.download_context():
            with self.assertRaises(RateLimitError):
                self.rr.get_chapter_content("https://www.royalroad.com/fiction/1/s/chapter/3/c")
        mock_get.assert_not_called()

    @patch("requests.Session.get")
    def test_real_chapter_with_marker_title_downloads(self, mock_get):
        mock_get.return_value = make_response(200, REAL_CHAPTER_HTML)
        content = self.rr.get_chapter_content("https://www.royalroad.com/fiction/1/s/chapter/2/c")
        self.assertIn("Real prose.", content)
        self.assertEqual(rate_limiter.get_status("royalroad")["consecutive_429s"], 0)

    @patch("requests.Session.get")
    def test_plain_503_is_an_http_error_not_a_challenge(self, mock_get):
        mock_get.return_value = make_response(503, "Service Unavailable")
        with self.assertRaises(requests.HTTPError):
            self.rr.get_chapter_content("https://www.royalroad.com/fiction/1/s/chapter/2/c")
        self.assertEqual(rate_limiter.is_in_cooldown("royalroad"), 0.0)


class TestRoyalRoadPoliteness(unittest.TestCase):
    def test_503_is_not_auto_retried(self):
        req = PoliteRequester(delay_range=(0, 0), source_key="royalroad")
        forcelist = req.session.get_adapter("https://www.royalroad.com").max_retries.status_forcelist
        self.assertNotIn(503, forcelist)
        self.assertNotIn(429, forcelist)

    def test_builtin_conservative_defaults(self):
        rate_limiter.reset()
        defaults = BUILTIN_SOURCE_DEFAULTS["royalroad"]
        self.assertLessEqual(defaults["rate_limit_requests_per_minute"], 10)
        self.assertGreaterEqual(defaults["rate_limit_min_interval_seconds"], 5.0)
        limits = rate_limiter.get_configured_limits("royalroad")
        self.assertEqual(limits["rate_limit_requests_per_minute"], defaults["rate_limit_requests_per_minute"])
        self.assertGreater(limits["max_downloads_per_cycle"], 0)

    def test_honest_user_agent_without_browser_navigation_headers(self):
        with patch("scrollarr.sources.royalroad.config_manager.get") as mock_cfg:
            mock_cfg.side_effect = lambda k, d=None: {
                "royalroad_user_agent": "Scrollarr/1.0 (personal-use reader)"
            }.get(k, d)
            rr = RoyalRoadSource()
        self.assertEqual(rr.requester.headers["User-Agent"], "Scrollarr/1.0 (personal-use reader)")
        self.assertNotIn("Sec-Fetch-Mode", rr.requester.headers)

    def test_empty_royalroad_user_agent_falls_back_to_global(self):
        with patch("scrollarr.sources.royalroad.config_manager.get") as mock_cfg:
            mock_cfg.side_effect = lambda k, d=None: {"royalroad_user_agent": ""}.get(k, d)
            rr = RoyalRoadSource()
        self.assertIn("Mozilla", rr.requester.headers["User-Agent"])


if __name__ == "__main__":
    unittest.main()
