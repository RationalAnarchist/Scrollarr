import time
import random
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from typing import Dict, Optional
from .config import config_manager
from .rate_limiter import rate_limiter, RateLimitError, parse_retry_after, resolve_source_key


class PoliteRequester:
    """
    A wrapper around requests to be polite to servers.
    Enforces per-source global rate limits, adds random delays between requests,
    handles HTTP 429 cooldowns cleanly, and uses realistic browser headers.
    """
    def __init__(self, delay_range: tuple = None, source_key: Optional[str] = None):
        if delay_range is None:
            min_delay = config_manager.get('min_delay', 2.0)
            max_delay = config_manager.get('max_delay', 5.0)
            self.delay_range = (min_delay, max_delay)
        else:
            self.delay_range = delay_range

        self.source_key = source_key

        self.headers = {
            'User-Agent': config_manager.get('user_agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'),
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
        # HTTP 429 is handled explicitly via the shared SourceRateLimiter cooldown
        # so we don't blindly hammer rate-limited sites with rapid retries.
        self.session = requests.Session()
        retries = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[500, 502, 503, 504, 525],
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

    def get(self, url: str, timeout: int = 30) -> requests.Response:
        """
        Sends a GET request to the specified URL while respecting global per-source
        rate limits and polite random delays.

        Args:
            url: The URL to fetch.
            timeout: Request timeout in seconds.

        Returns:
            requests.Response: The response object.
        """
        bucket = resolve_source_key(self.source_key, url)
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

            response.raise_for_status()
            rate_limiter.record_success(bucket)
            return response
        finally:
            rate_limiter.release(bucket, url)
