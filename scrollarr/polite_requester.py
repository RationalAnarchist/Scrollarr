import time
import random
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from typing import Callable, Dict, Optional
from .config import config_manager
from .rate_limiter import (
    rate_limiter,
    RateLimitError,
    ChallengeDetectedError,
    parse_retry_after,
    resolve_source_key,
)

DEFAULT_BROWSER_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)

# Text fragments found on anti-bot interstitial pages (Cloudflare and site-specific variants).
CHALLENGE_MARKERS = (
    "checking your connection",
    "just a moment",
    "verify you are human",
    "attention required",
    "enable javascript and cookies to continue",
)

# Status codes Cloudflare uses for challenge / block pages.
_CHALLENGE_STATUS_CODES = (403, 503)


def _header(response, name: str) -> str:
    headers = getattr(response, 'headers', None)
    if headers is None or not hasattr(headers, 'get'):
        return ''
    val = headers.get(name)
    return val.strip().lower() if isinstance(val, str) else ''


def is_challenge_response(response) -> bool:
    """
    Returns True if the response looks like an anti-bot challenge rather than real content:
    - Cloudflare's explicit `cf-mitigated: challenge` header, or
    - a 403/503 whose body contains a known interstitial marker.
    """
    if _header(response, 'cf-mitigated') == 'challenge':
        return True

    status = getattr(response, 'status_code', None)
    if isinstance(status, int) and status in _CHALLENGE_STATUS_CODES:
        text = getattr(response, 'text', None)
        if isinstance(text, str):
            snippet = text[:50000].lower()
            if any(marker in snippet for marker in CHALLENGE_MARKERS):
                return True
    return False


class PoliteRequester:
    """
    A wrapper around requests to be polite to servers.
    Enforces per-source global rate limits, adds random delays between requests,
    handles HTTP 429 and anti-bot challenge responses as cooldown signals (never retrying
    them immediately), and sends consistent request headers.
    """
    def __init__(
        self,
        delay_range: tuple = None,
        source_key: Optional[str] = None,
        user_agent: Optional[str] = None,
        challenge_detector: Optional[Callable[[requests.Response], bool]] = None,
    ):
        if delay_range is None:
            min_delay = config_manager.get('min_delay', 2.0)
            max_delay = config_manager.get('max_delay', 5.0)
            self.delay_range = (min_delay, max_delay)
        else:
            self.delay_range = delay_range

        self.source_key = source_key
        self.challenge_detector = challenge_detector

        if user_agent:
            # An honest, non-browser client identity: don't pretend to be a browser
            # navigation with Sec-Fetch-* headers that our TLS fingerprint can't back up.
            self.headers = {
                'User-Agent': user_agent,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
            }
        else:
            self.headers = {
                'User-Agent': config_manager.get('user_agent', DEFAULT_BROWSER_USER_AGENT),
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Site': 'none',
                'Sec-Fetch-User': '?1',
            }
        self.cookies = {}

        # Configure session with retries for transient 5xx errors only.
        # HTTP 429 and 503 are handled explicitly via the shared SourceRateLimiter cooldown:
        # Cloudflare serves challenges as 403/503, and instantly retrying them is exactly
        # the pattern that keeps a client blocked.
        self.session = requests.Session()
        retries = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[500, 502, 504, 525],
            allowed_methods=["GET", "POST"],
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

    def set_cookies(self, cookies: Dict):
        """
        Sets cookies for subsequent requests.
        """
        self.cookies = cookies

    def _is_challenge(self, response) -> bool:
        if is_challenge_response(response):
            return True
        if self.challenge_detector is not None:
            try:
                return bool(self.challenge_detector(response))
            except Exception:
                return False
        return False

    def get(self, url: str, timeout: int = 30, source_key: Optional[str] = None) -> requests.Response:
        """
        Sends a GET request to the specified URL while respecting global per-source
        rate limits and polite random delays.

        Args:
            url: The URL to fetch.
            timeout: Request timeout in seconds.
            source_key: Optional rate-limit bucket override for this request
                (e.g. a separate bucket for lightweight RSS feed requests).

        Returns:
            requests.Response: The response object.
        """
        bucket = resolve_source_key(source_key or self.source_key, url)
        delay = random.uniform(*self.delay_range)
        rate_limiter.acquire(bucket, min_delay=delay, dedup_key=url)

        try:
            response = self.session.get(url, headers=self.headers, cookies=self.cookies, timeout=timeout)

            if response.status_code == 429:
                headers = getattr(response, 'headers', None) or {}
                retry_after = parse_retry_after(headers.get('Retry-After'))
                cooldown = rate_limiter.record_rate_limit(bucket, retry_after=retry_after)
                raise RateLimitError(
                    bucket,
                    retry_after=cooldown,
                    message=(
                        f"HTTP 429 Too Many Requests from '{bucket}'. "
                        f"Pausing requests to this source for ~{max(1, int(round(cooldown)))}s."
                    ),
                )

            if self._is_challenge(response):
                retry_after = parse_retry_after(_header(response, 'retry-after') or None)
                cooldown = rate_limiter.record_rate_limit(
                    bucket, retry_after=retry_after, reason="anti-bot challenge"
                )
                raise ChallengeDetectedError(
                    bucket,
                    retry_after=cooldown,
                    message=(
                        f"'{bucket}' returned an anti-bot (bot-check) challenge page for {url} "
                        f"(HTTP {response.status_code}). Slowing down and pausing requests to this "
                        f"source for ~{max(1, int(round(cooldown)))}s."
                    ),
                )

            response.raise_for_status()
            rate_limiter.record_success(bucket)
            return response
        finally:
            rate_limiter.release(bucket, url)
