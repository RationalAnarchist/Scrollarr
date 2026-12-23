import contextlib
import contextvars
import email.utils
import heapq
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set
from urllib.parse import urlparse

from .config import config_manager

logger = logging.getLogger(__name__)

# Strict request priority levels (lower integer = higher priority)
PRIORITY_INTERACTIVE = 0  # User-initiated UI/API actions (/api/lookup, /api/add, manual update)
PRIORITY_DOWNLOAD = 1     # Background chapter downloads
PRIORITY_POLLING = 2      # Background update checks & metadata backfill

_PRIORITY_NAMES = {
    PRIORITY_INTERACTIVE: "interactive",
    PRIORITY_DOWNLOAD: "download",
    PRIORITY_POLLING: "background",
}

_NAME_TO_PRIORITY = {
    "interactive": PRIORITY_INTERACTIVE,
    "download": PRIORITY_DOWNLOAD,
    "background": PRIORITY_POLLING,
    "polling": PRIORITY_POLLING,
}

# Context variable tracking the priority of the current thread/task
_request_priority: contextvars.ContextVar[int] = contextvars.ContextVar(
    "scrollarr_request_priority", default=PRIORITY_INTERACTIVE
)

# Built-in conservative defaults for known strict sources.
# Users can override any of these per source via Source.config in the Sources UI.
BUILTIN_SOURCE_DEFAULTS: Dict[str, Dict] = {
    "ao3": {
        "rate_limit_requests_per_minute": 6,
        "rate_limit_min_interval_seconds": 8.0,
        "max_polls_per_cycle": 8,
        "max_downloads_per_cycle": 5,
    },
    # Royal Road sits behind Cloudflare; bursts of requests trigger bot-check challenges.
    "royalroad": {
        "rate_limit_requests_per_minute": 8,
        "rate_limit_min_interval_seconds": 6.0,
        "max_polls_per_cycle": 20,
        "max_downloads_per_cycle": 10,
    },
    # Royal Road's RSS syndication feed gets its own bucket so page/chapter blocks
    # don't stop new-chapter detection. Feeds are lightweight but still kept polite.
    "royalroad-feed": {
        "rate_limit_requests_per_minute": 12,
        "rate_limit_min_interval_seconds": 3.0,
    },
}

# Fallback hostname -> canonical source key mapping when PoliteRequester is used
# without an explicit source_key.
HOST_TO_SOURCE_KEY: Dict[str, str] = {
    "archiveofourown.org": "ao3",
    "www.archiveofourown.org": "ao3",
    "royalroad.com": "royalroad",
    "www.royalroad.com": "royalroad",
    "forums.spacebattles.com": "spacebattles",
    "forums.sufficientvelocity.com": "sufficientvelocity",
    "forum.questionablequesting.com": "questionablequesting",
    "www.fanfiction.net": "fanfiction",
    "fanfiction.net": "fanfiction",
    "www.scribblehub.com": "scribblehub",
    "scribblehub.com": "scribblehub",
    "www.patreon.com": "patreon",
    "patreon.com": "patreon",
    "www.wattpad.com": "wattpad",
    "www.webnovel.com": "webnovel",
    "www.inkitt.com": "inkitt",
    "tapas.io": "tapas",
    "kemono.su": "kemono",
    "kemono.cr": "kemono",
    "kemono.party": "kemono",
    "pawchive.st": "pawchive",
}


class RateLimitError(Exception):
    """Raised when a source is rate-limited (HTTP 429 cooldown or wait cap exceeded)."""

    def __init__(self, source_key: str, retry_after: float = 60.0, message: Optional[str] = None):
        self.source_key = source_key
        self.retry_after = max(0.0, float(retry_after))
        if message is None:
            wait_secs = max(1, int(round(self.retry_after)))
            message = (
                f"Source '{source_key}' is currently rate-limited. "
                f"Please retry in ~{wait_secs}s."
            )
        super().__init__(message)


class ChallengeDetectedError(RateLimitError, RuntimeError):
    """
    Raised when a source answers with an anti-bot challenge (e.g. Cloudflare "Just a moment...").
    Treated exactly like a rate limit: the source is cooled down and throttled rather than retried.
    """


class SourceInErrorStateError(RateLimitError):
    """Raised when a source has been flagged in error state after hitting adaptive rate floors."""

    def __init__(self, source_key: str, reason: str, retry_after: float = 300.0):
        self.reason = reason
        super().__init__(source_key, retry_after=retry_after, message=reason)


class DuplicateQueueItemError(Exception):
    """Raised when a background caller attempts to queue an item already queued or in-flight."""

    def __init__(self, source_key: str, dedup_key: str):
        self.source_key = source_key
        self.dedup_key = dedup_key
        super().__init__(f"Item '{dedup_key}' is already queued or in-flight for source '{source_key}'.")


def parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    """Parses an HTTP Retry-After header (seconds or HTTP-date) into seconds."""
    if not header_value:
        return None
    val = str(header_value).strip()
    if not val:
        return None
    try:
        seconds = float(val)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = (dt - datetime.now(timezone.utc)).total_seconds()
            return max(0.0, delta)
    except Exception:
        pass
    return None


def resolve_source_key(source_key: Optional[str] = None, url: Optional[str] = None) -> str:
    """Resolves a canonical rate-limit bucket key from source_key or URL."""
    if source_key:
        return source_key.strip().lower()
    if url:
        try:
            host = (urlparse(url).netloc or "").split(":")[0].lower()
            if host in HOST_TO_SOURCE_KEY:
                return HOST_TO_SOURCE_KEY[host]
            if host:
                return host
        except Exception:
            pass
    return "default"


def _normalize_priority(priority) -> int:
    if isinstance(priority, int):
        return priority
    if isinstance(priority, str):
        return _NAME_TO_PRIORITY.get(priority.strip().lower(), PRIORITY_INTERACTIVE)
    return PRIORITY_INTERACTIVE


def _safe_cfg_bool(key: str, default: bool) -> bool:
    val = config_manager.get(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        if val.lower() in ("true", "1", "yes"):
            return True
        if val.lower() in ("false", "0", "no"):
            return False
    return default


def _safe_cfg_float(key: str, default: float) -> float:
    val = config_manager.get(key, default)
    try:
        return float(val)
    except (TypeError, ValueError):
        return float(default)


def _safe_cfg_int(key: str, default: int) -> int:
    val = config_manager.get(key, default)
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return int(default)


@dataclass(order=True)
class _QueueTicket:
    priority: int
    seq: int
    dedup_key: Optional[str] = field(compare=False, default=None)
    cancelled: bool = field(compare=False, default=False)


class _SourceState:
    def __init__(self):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.timestamps: deque = deque()
        self.last_request_time: Optional[float] = None
        self.blocked_until: float = 0.0              # Interactive cooldown (user lookups/adds)
        self.background_blocked_until: float = 0.0   # Longer hold-off for background polling & downloads
        self.consecutive_429s: int = 0
        self.total_429s: int = 0
        self.clean_successes: int = 0
        self.last_429_mono: Optional[float] = None
        self.last_429_wall: Optional[str] = None

        # Priority queue & deduplication state
        self.queue: List[_QueueTicket] = []
        self.seq_counter: int = 0
        self.queued_keys: Dict[str, _QueueTicket] = {}
        self.in_flight_keys: Set[str] = set()

        # Adaptive AIMD rate overrides & error state
        self.adaptive_rpm: Optional[int] = None
        self.adaptive_min_interval: Optional[float] = None
        self.adaptive_max_polls: Optional[int] = None
        self.adaptive_max_downloads: Optional[int] = None
        self.in_error_state: bool = False
        self.error_reason: Optional[str] = None


class SourceRateLimiter:
    """
    Process-wide, thread-safe per-source priority queue and adaptive rate limiter:
    - Strict per-source priority queue: interactive (0) > download (1) > polling (2)
    - Queue & in-flight deduplication via `dedup_key`
    - Rolling 60-second request window cap and minimum inter-request spacing
    - Adaptive AIMD throttling on HTTP 429 with configurable floors, gradual recovery,
      optional persistence, and automatic error-state flagging + alerting
    """

    WINDOW_SECONDS = 60.0
    INTERACTIVE_MAX_COOLDOWN_WAIT = 15.0
    INTERACTIVE_BACKGROUND_HOLD_SECONDS = 60.0  # Keep background quiet while user interacts with a source
    MIN_COOLDOWN_SECONDS = 10.0
    DEFAULT_COOLDOWN_SECONDS = 60.0
    MAX_INTERACTIVE_COOLDOWN_SECONDS = 300.0
    MIN_BACKGROUND_COOLDOWN_SECONDS = 300.0     # Hold background jobs off for at least 5 min after a 429
    MAX_BACKGROUND_COOLDOWN_SECONDS = 1800.0    # Cap background hold-off at 30 min
    MAX_COOLDOWN_SECONDS = 900.0
    RECOVERY_SUCCESS_THRESHOLD = 25
    RECOVERY_QUIET_SECONDS = 900.0  # 15 minutes since last 429 before stepping rate up

    def __init__(self):
        self._registry_lock = threading.Lock()
        self._states: Dict[str, _SourceState] = {}
        self._source_configs: Dict[str, Dict] = {}
        self._on_persist: Optional[Callable[[str, Dict], None]] = None
        self._on_error_state: Optional[Callable[[str, str, Dict], None]] = None

    def set_callbacks(
        self,
        on_persist: Optional[Callable[[str, Dict], None]] = None,
        on_error_state: Optional[Callable[[str, str, Dict], None]] = None,
    ):
        """Registers optional persistence and error-state notification hooks."""
        with self._registry_lock:
            if on_persist is not None:
                self._on_persist = on_persist
            if on_error_state is not None:
                self._on_error_state = on_error_state

    def _get_state(self, source_key: str) -> _SourceState:
        key = resolve_source_key(source_key)
        with self._registry_lock:
            state = self._states.get(key)
            if state is None:
                state = _SourceState()
                self._states[key] = state
            return state

    def reset(self, source_key: Optional[str] = None):
        """Resets all in-memory state and configs (primarily for tests)."""
        with self._registry_lock:
            if source_key is None:
                self._states.clear()
                self._source_configs.clear()
            else:
                key = resolve_source_key(source_key)
                self._states.pop(key, None)
                self._source_configs.pop(key, None)

    @staticmethod
    def get_current_priority() -> int:
        return _request_priority.get()

    @contextlib.contextmanager
    def priority_context(self, priority):
        token = _request_priority.set(_normalize_priority(priority))
        try:
            yield
        finally:
            _request_priority.reset(token)

    @contextlib.contextmanager
    def background_context(self):
        """Context manager marking outgoing requests as background polling priority (2)."""
        with self.priority_context(PRIORITY_POLLING):
            yield

    @contextlib.contextmanager
    def polling_context(self):
        """Alias for background_context (priority 2)."""
        with self.priority_context(PRIORITY_POLLING):
            yield

    @contextlib.contextmanager
    def download_context(self):
        """Context manager marking outgoing requests as chapter download priority (1)."""
        with self.priority_context(PRIORITY_DOWNLOAD):
            yield

    @contextlib.contextmanager
    def interactive_context(self):
        """Context manager marking outgoing requests as highest interactive priority (0)."""
        with self.priority_context(PRIORITY_INTERACTIVE):
            yield

    def configure_source(self, source_key: str, config: Optional[Dict]):
        """Applies per-source rate limit settings and restored adaptive state from Source.config JSON."""
        key = resolve_source_key(source_key)
        extracted: Dict = {}
        adaptive_data: Optional[Dict] = None

        if isinstance(config, dict):
            for field_name in (
                "rate_limit_requests_per_minute",
                "rate_limit_min_interval_seconds",
                "max_polls_per_cycle",
                "max_downloads_per_cycle",
            ):
                if field_name in config and config[field_name] is not None and config[field_name] != "":
                    try:
                        val = float(config[field_name])
                        if field_name == "rate_limit_min_interval_seconds":
                            extracted[field_name] = max(0.0, val)
                        else:
                            extracted[field_name] = max(0, int(val))
                    except (TypeError, ValueError):
                        logger.warning(f"Invalid rate limit config {field_name}={config[field_name]!r} for source '{key}'")

            if isinstance(config.get("_adaptive"), dict):
                adaptive_data = config["_adaptive"]

        with self._registry_lock:
            self._source_configs[key] = extracted

        if adaptive_data is not None:
            state = self._get_state(key)
            with state.lock:
                if adaptive_data.get("adaptive_rpm") is not None:
                    try:
                        state.adaptive_rpm = max(1, int(adaptive_data["adaptive_rpm"]))
                    except (TypeError, ValueError):
                        pass
                if adaptive_data.get("adaptive_min_interval") is not None:
                    try:
                        state.adaptive_min_interval = max(0.0, float(adaptive_data["adaptive_min_interval"]))
                    except (TypeError, ValueError):
                        pass
                if adaptive_data.get("adaptive_max_polls") is not None:
                    try:
                        state.adaptive_max_polls = max(1, int(adaptive_data["adaptive_max_polls"]))
                    except (TypeError, ValueError):
                        pass
                if adaptive_data.get("adaptive_max_downloads") is not None:
                    try:
                        state.adaptive_max_downloads = max(1, int(adaptive_data["adaptive_max_downloads"]))
                    except (TypeError, ValueError):
                        pass
                if "in_error_state" in adaptive_data:
                    state.in_error_state = bool(adaptive_data["in_error_state"])
                if adaptive_data.get("error_reason"):
                    state.error_reason = str(adaptive_data["error_reason"])
                if adaptive_data.get("last_429_wall"):
                    state.last_429_wall = str(adaptive_data["last_429_wall"])

    def get_configured_limits(self, source_key: str) -> Dict:
        """
        Returns the configured ceiling limits (before adaptive throttling) by merging:
        1. Per-source DB config override
        2. Built-in per-source defaults (e.g. AO3)
        3. Global config defaults
        """
        key = resolve_source_key(source_key)
        with self._registry_lock:
            override = dict(self._source_configs.get(key, {}))

        builtin = BUILTIN_SOURCE_DEFAULTS.get(key, {})

        def _pick(field_name: str, global_key: str, fallback, cast):
            for candidate in (
                override.get(field_name),
                builtin.get(field_name),
                config_manager.get(global_key, fallback),
            ):
                if candidate is None or candidate == "":
                    continue
                try:
                    return cast(candidate)
                except (TypeError, ValueError):
                    continue
            return cast(fallback)

        return {
            "rate_limit_requests_per_minute": max(
                0, _pick("rate_limit_requests_per_minute", "default_source_requests_per_minute", 30, lambda v: int(float(v)))
            ),
            "rate_limit_min_interval_seconds": max(
                0.0, _pick("rate_limit_min_interval_seconds", "default_source_min_interval_seconds", 0.0, float)
            ),
            "max_polls_per_cycle": max(
                0, _pick("max_polls_per_cycle", "default_max_polls_per_source_per_cycle", 0, lambda v: int(float(v)))
            ),
            "max_downloads_per_cycle": max(
                0, _pick("max_downloads_per_cycle", "default_max_downloads_per_source_per_cycle", 0, lambda v: int(float(v)))
            ),
        }

    def get_effective_limits(self, source_key: str) -> Dict:
        """Returns the currently active limits (configured limits with any adaptive adjustments applied)."""
        key = resolve_source_key(source_key)
        cfg = self.get_configured_limits(key)
        state = self._get_state(key)

        with state.lock:
            eff_rpm = cfg["rate_limit_requests_per_minute"]
            if state.adaptive_rpm is not None:
                eff_rpm = min(eff_rpm, state.adaptive_rpm) if eff_rpm > 0 else state.adaptive_rpm

            eff_interval = cfg["rate_limit_min_interval_seconds"]
            if state.adaptive_min_interval is not None:
                eff_interval = max(eff_interval, state.adaptive_min_interval)

            eff_polls = state.adaptive_max_polls if state.adaptive_max_polls is not None else cfg["max_polls_per_cycle"]
            eff_downloads = (
                state.adaptive_max_downloads if state.adaptive_max_downloads is not None else cfg["max_downloads_per_cycle"]
            )

        return {
            "rate_limit_requests_per_minute": max(0, int(eff_rpm)),
            "rate_limit_min_interval_seconds": max(0.0, float(eff_interval)),
            "max_polls_per_cycle": max(0, int(eff_polls)),
            "max_downloads_per_cycle": max(0, int(eff_downloads)),
        }

    def _snapshot_adaptive_locked(self, state: _SourceState) -> Dict:
        data: Dict = {}
        if state.adaptive_rpm is not None:
            data["adaptive_rpm"] = state.adaptive_rpm
        if state.adaptive_min_interval is not None:
            data["adaptive_min_interval"] = state.adaptive_min_interval
        if state.adaptive_max_polls is not None:
            data["adaptive_max_polls"] = state.adaptive_max_polls
        if state.adaptive_max_downloads is not None:
            data["adaptive_max_downloads"] = state.adaptive_max_downloads
        if state.in_error_state:
            data["in_error_state"] = True
            if state.error_reason:
                data["error_reason"] = state.error_reason
        if state.last_429_wall:
            data["last_429_wall"] = state.last_429_wall
        return data

    def _persist_adaptive(self, key: str, adaptive_snapshot: Dict):
        cb = self._on_persist
        if cb:
            try:
                cb(key, adaptive_snapshot)
            except Exception as e:
                logger.warning(f"Failed to persist adaptive rate state for '{key}': {e}")

    def is_in_cooldown(self, source_key: str) -> float:
        """Returns remaining interactive 429 cooldown seconds for this source (0.0 if clear)."""
        state = self._get_state(source_key)
        now = time.monotonic()
        with state.lock:
            remaining = state.blocked_until - now
            return remaining if remaining > 0 else 0.0

    def is_background_in_cooldown(self, source_key: str) -> float:
        """Returns remaining background hold-off seconds (polling/downloads) for this source."""
        state = self._get_state(source_key)
        now = time.monotonic()
        with state.lock:
            remaining = max(state.blocked_until, state.background_blocked_until) - now
            return remaining if remaining > 0 else 0.0

    def is_in_error_state(self, source_key: str) -> bool:
        """Returns True if the source is flagged in error state."""
        state = self._get_state(source_key)
        with state.lock:
            return state.in_error_state

    def is_queued_or_in_flight(self, source_key: str, dedup_key: str) -> bool:
        """Returns True if dedup_key is currently queued or in-flight for source_key."""
        if not dedup_key:
            return False
        state = self._get_state(source_key)
        with state.lock:
            return dedup_key in state.queued_keys or dedup_key in state.in_flight_keys

    def reset_adaptive(self, source_key: str):
        """Resets adaptive throttling, cooldown, and error state for a source back to configured limits."""
        key = resolve_source_key(source_key)
        state = self._get_state(key)
        with state.lock:
            state.adaptive_rpm = None
            state.adaptive_min_interval = None
            state.adaptive_max_polls = None
            state.adaptive_max_downloads = None
            state.in_error_state = False
            state.error_reason = None
            state.blocked_until = 0.0
            state.background_blocked_until = 0.0
            state.consecutive_429s = 0
            state.clean_successes = 0
            state.last_429_mono = None
            state.last_429_wall = None
            state.cond.notify_all()
        self._persist_adaptive(key, {})
        logger.info(f"Reset adaptive rate limits and cleared error state for source '{key}'.")

    def adjust_queue_throughput(
        self,
        source_key: str,
        *,
        max_polls_per_cycle: Optional[int] = None,
        max_downloads_per_cycle: Optional[int] = None,
        nudge_rpm_up: bool = False,
    ) -> Dict:
        """
        Called by the daily queue health check to adjust a source's cycle caps
        or gently recover adapted RPM when a queue is backing up cleanly.
        """
        key = resolve_source_key(source_key)
        cfg = self.get_configured_limits(key)
        state = self._get_state(key)
        changed = False

        with state.lock:
            if max_polls_per_cycle is not None:
                target = None if max_polls_per_cycle == cfg["max_polls_per_cycle"] else max(1, int(max_polls_per_cycle))
                if state.adaptive_max_polls != target:
                    state.adaptive_max_polls = target
                    changed = True

            if max_downloads_per_cycle is not None:
                target = (
                    None
                    if max_downloads_per_cycle == cfg["max_downloads_per_cycle"]
                    else max(1, int(max_downloads_per_cycle))
                )
                if state.adaptive_max_downloads != target:
                    state.adaptive_max_downloads = target
                    changed = True

            if nudge_rpm_up and state.adaptive_rpm is not None and not state.in_error_state:
                ceiling_rpm = cfg["rate_limit_requests_per_minute"]
                if ceiling_rpm > 0 and state.adaptive_rpm < ceiling_rpm:
                    state.adaptive_rpm = min(ceiling_rpm, state.adaptive_rpm + 1)
                    if state.adaptive_rpm >= ceiling_rpm:
                        state.adaptive_rpm = None
                    changed = True

            snapshot = self._snapshot_adaptive_locked(state)

        if changed:
            self._persist_adaptive(key, snapshot)
        return self.get_status(key)

    def record_rate_limit(
        self, source_key: str, retry_after: Optional[float] = None, reason: str = "HTTP 429"
    ) -> float:
        """
        Records an HTTP 429 response for a source:
        1. Activates a shared cooldown (Retry-After or exponential backoff).
        2. Adaptively tightens RPM / spacing (AIMD multiplicative decrease).
        3. Flags the source in Error State and notifies the user if it hits 429s
           at the configured floor or exceeds the consecutive error streak threshold.
        """
        key = resolve_source_key(source_key)
        cfg = self.get_configured_limits(key)
        state = self._get_state(key)
        now = time.monotonic()
        now_iso = datetime.now(timezone.utc).isoformat()

        adaptive_enabled = _safe_cfg_bool("adaptive_rate_limiting_enabled", True)
        rpm_floor = max(1, _safe_cfg_int("adaptive_min_rpm_floor", 2))
        interval_ceiling = max(1.0, _safe_cfg_float("adaptive_max_interval_ceiling", 30.0))
        error_streak_threshold = max(1, _safe_cfg_int("adaptive_error_streak_threshold", 3))

        entered_error_state = False
        error_reason = None
        should_persist = False

        with state.lock:
            state.consecutive_429s += 1
            state.total_429s += 1
            state.clean_successes = 0
            state.last_429_mono = now
            state.last_429_wall = now_iso

            if retry_after is not None and retry_after > 0:
                cooldown = min(max(float(retry_after), self.MIN_COOLDOWN_SECONDS), self.MAX_INTERACTIVE_COOLDOWN_SECONDS)
            else:
                cooldown = min(
                    self.DEFAULT_COOLDOWN_SECONDS * (2 ** (state.consecutive_429s - 1)),
                    self.MAX_INTERACTIVE_COOLDOWN_SECONDS,
                )
            bg_cooldown = min(
                max(cooldown * 3.0, self.MIN_BACKGROUND_COOLDOWN_SECONDS * state.consecutive_429s),
                self.MAX_BACKGROUND_COOLDOWN_SECONDS,
            )
            state.blocked_until = max(state.blocked_until, now + cooldown)
            state.background_blocked_until = max(state.background_blocked_until, now + bg_cooldown)
            applied = state.blocked_until - now
            bg_applied = state.background_blocked_until - now

            if adaptive_enabled:
                cur_rpm = (
                    state.adaptive_rpm
                    if state.adaptive_rpm is not None
                    else (cfg["rate_limit_requests_per_minute"] or 30)
                )
                cur_interval = (
                    state.adaptive_min_interval
                    if state.adaptive_min_interval is not None
                    else cfg["rate_limit_min_interval_seconds"]
                )

                at_floor = (cur_rpm <= rpm_floor) and (cur_interval >= interval_ceiling)
                hit_streak = state.consecutive_429s >= error_streak_threshold

                if at_floor or hit_streak:
                    if not state.in_error_state:
                        entered_error_state = True
                    state.in_error_state = True
                    error_reason = (
                        f"Source '{key}' hit repeated {reason} rate limits "
                        f"(streak={state.consecutive_429s}, rate={cur_rpm} req/min, spacing={cur_interval:.1f}s). "
                        f"Automatic background activity has been paused until reset or recovery."
                    )
                    state.error_reason = error_reason
                    should_persist = True
                else:
                    # Multiplicative decrease for RPM, multiplicative/additive increase for spacing
                    if cur_rpm > rpm_floor:
                        new_rpm = max(rpm_floor, min(cur_rpm - 1, int(cur_rpm * 0.7)))
                    else:
                        new_rpm = rpm_floor

                    new_interval = min(
                        interval_ceiling,
                        round(max(cur_interval * 1.5, cur_interval + 2.0), 1),
                    )
                    state.adaptive_rpm = new_rpm
                    state.adaptive_min_interval = new_interval
                    should_persist = True
                    logger.warning(
                        f"Adaptively tightened rate limit for '{key}': "
                        f"{cur_rpm} -> {new_rpm} req/min, {cur_interval:.1f}s -> {new_interval:.1f}s spacing."
                    )

            snapshot = self._snapshot_adaptive_locked(state)
            state.cond.notify_all()

        logger.warning(
            f"Source '{key}' hit rate limit ({reason}, streak={state.consecutive_429s}). "
            f"User cooldown: {applied:.0f}s; background polling/downloads held off for {bg_applied:.0f}s."
        )

        if should_persist:
            self._persist_adaptive(key, snapshot)

        if entered_error_state and error_reason:
            logger.error(f"Source '{key}' flagged in ERROR state: {error_reason}")
            cb = self._on_error_state
            if cb:
                try:
                    cb(key, error_reason, self.get_status(key))
                except Exception as e:
                    logger.error(f"Failed to dispatch error-state callback for '{key}': {e}")

        return applied

    def record_success(self, source_key: str):
        """
        Resets consecutive 429 streak and, after sustained clean operation,
        gradually recovers adapted limits back toward configured ceilings (AIMD).
        """
        key = resolve_source_key(source_key)
        cfg = self.get_configured_limits(key)
        state = self._get_state(key)
        now = time.monotonic()
        adaptive_enabled = _safe_cfg_bool("adaptive_rate_limiting_enabled", True)
        should_persist = False

        with state.lock:
            state.consecutive_429s = 0
            state.clean_successes += 1

            # A successful request (e.g. manual lookup/update) clears error state
            if state.in_error_state:
                state.in_error_state = False
                state.error_reason = None
                should_persist = True
                logger.info(f"Source '{key}' recovered from error state after a successful request.")

            if adaptive_enabled and (state.adaptive_rpm is not None or state.adaptive_min_interval is not None):
                quiet_ok = (
                    state.last_429_mono is None
                    or (now - state.last_429_mono) >= self.RECOVERY_QUIET_SECONDS
                )
                if state.clean_successes >= self.RECOVERY_SUCCESS_THRESHOLD and quiet_ok:
                    ceiling_rpm = cfg["rate_limit_requests_per_minute"]
                    ceiling_interval = cfg["rate_limit_min_interval_seconds"]

                    if state.adaptive_rpm is not None:
                        if ceiling_rpm > 0 and state.adaptive_rpm < ceiling_rpm:
                            state.adaptive_rpm = min(ceiling_rpm, state.adaptive_rpm + 1)
                        if ceiling_rpm == 0 or state.adaptive_rpm >= ceiling_rpm:
                            state.adaptive_rpm = None

                    if state.adaptive_min_interval is not None:
                        if state.adaptive_min_interval > ceiling_interval:
                            state.adaptive_min_interval = max(
                                ceiling_interval, round(state.adaptive_min_interval - 0.5, 1)
                            )
                        if state.adaptive_min_interval <= ceiling_interval:
                            state.adaptive_min_interval = None

                    state.clean_successes = 0
                    should_persist = True
                    logger.info(
                        f"Gradually recovered adaptive rate limit for '{key}': "
                        f"rpm={state.adaptive_rpm or ceiling_rpm}, "
                        f"spacing={state.adaptive_min_interval if state.adaptive_min_interval is not None else ceiling_interval}s."
                    )

            snapshot = self._snapshot_adaptive_locked(state)

        if should_persist:
            self._persist_adaptive(key, snapshot)

    def get_status(self, source_key: str) -> Dict:
        """Returns configured limits, active adapted limits, queue depth, and health metrics."""
        key = resolve_source_key(source_key)
        cfg = self.get_configured_limits(key)
        eff = self.get_effective_limits(key)
        state = self._get_state(key)
        now = time.monotonic()

        with state.lock:
            self._prune_locked(state, now)
            in_window = len(state.timestamps)
            cooldown = max(0.0, state.blocked_until - now)
            bg_cooldown = max(0.0, max(state.blocked_until, state.background_blocked_until) - now)
            consecutive_429s = state.consecutive_429s
            total_429s = state.total_429s
            clean_successes = state.clean_successes
            in_error = state.in_error_state
            error_reason = state.error_reason
            last_429_wall = state.last_429_wall
            queue_depth = sum(1 for t in state.queue if not t.cancelled)
            in_flight_count = len(state.in_flight_keys)
            is_adapted = (
                state.adaptive_rpm is not None
                or state.adaptive_min_interval is not None
                or state.adaptive_max_polls is not None
                or state.adaptive_max_downloads is not None
            )

        return {
            **eff,
            "configured_requests_per_minute": cfg["rate_limit_requests_per_minute"],
            "configured_min_interval_seconds": cfg["rate_limit_min_interval_seconds"],
            "configured_max_polls_per_cycle": cfg["max_polls_per_cycle"],
            "configured_max_downloads_per_cycle": cfg["max_downloads_per_cycle"],
            "is_adapted": is_adapted,
            "in_error_state": in_error,
            "error_reason": error_reason,
            "queue_depth": queue_depth,
            "in_flight_count": in_flight_count,
            "requests_last_minute": in_window,
            "cooldown_remaining_seconds": round(cooldown, 1),
            "background_cooldown_remaining_seconds": round(bg_cooldown, 1),
            "consecutive_429s": consecutive_429s,
            "total_429s": total_429s,
            "clean_successes": clean_successes,
            "last_429_at": last_429_wall,
        }

    def _prune_locked(self, state: _SourceState, now: float):
        cutoff = now - self.WINDOW_SECONDS
        while state.timestamps and state.timestamps[0] <= cutoff:
            state.timestamps.popleft()

    def _discard_cancelled_head_locked(self, state: _SourceState):
        while state.queue and state.queue[0].cancelled:
            heapq.heappop(state.queue)

    def release(self, source_key: str, dedup_key: Optional[str]):
        """Marks an in-flight request key as completed."""
        if not dedup_key:
            return
        state = self._get_state(source_key)
        with state.lock:
            state.in_flight_keys.discard(dedup_key)
            state.cond.notify_all()

    def acquire(
        self,
        source_key: str,
        *,
        priority=None,
        min_delay: float = 0.0,
        max_wait: Optional[float] = None,
        dedup_key: Optional[str] = None,
    ) -> float:
        """
        Enqueues the caller in this source's priority queue and waits until it reaches
        the head of the queue AND the source's rate-limit slot opens.

        Priority ordering:
        - PRIORITY_INTERACTIVE (0): UI lookups / add story / manual update
        - PRIORITY_DOWNLOAD (1): Chapter downloads
        - PRIORITY_POLLING (2): Background story update polling / metadata checks

        Deduplication:
        - If `dedup_key` is already queued or in-flight:
          - Background callers raise DuplicateQueueItemError.
          - Interactive callers upgrade the queued ticket's priority to 0.
        """
        key = resolve_source_key(source_key)
        prio = _normalize_priority(priority) if priority is not None else self.get_current_priority()
        state = self._get_state(key)

        total_slept = 0.0
        remaining_polite_delay = max(0.0, float(min_delay))
        ticket: Optional[_QueueTicket] = None
        owns_dedup_key = False

        with state.cond:
            # 1. Fail fast for background work if source is flagged in Error State
            if state.in_error_state and prio > PRIORITY_INTERACTIVE:
                raise SourceInErrorStateError(
                    key,
                    state.error_reason or f"Source '{key}' is in error state due to repeated rate limits.",
                    retry_after=max(60.0, state.blocked_until - time.monotonic()),
                )

            # 2. Queue & in-flight deduplication check
            if dedup_key:
                existing_ticket = state.queued_keys.get(dedup_key)
                if existing_ticket is not None and not existing_ticket.cancelled:
                    if prio < existing_ticket.priority:
                        existing_ticket.priority = prio
                        heapq.heapify(state.queue)
                        state.cond.notify_all()
                    if prio > PRIORITY_INTERACTIVE:
                        raise DuplicateQueueItemError(key, dedup_key)
                elif dedup_key in state.in_flight_keys and prio > PRIORITY_INTERACTIVE:
                    raise DuplicateQueueItemError(key, dedup_key)

            # 3. Enqueue our priority ticket
            state.seq_counter += 1
            ticket = _QueueTicket(priority=prio, seq=state.seq_counter, dedup_key=dedup_key)
            heapq.heappush(state.queue, ticket)
            if dedup_key and dedup_key not in state.queued_keys:
                state.queued_keys[dedup_key] = ticket
                owns_dedup_key = True
            state.cond.notify_all()

            try:
                while True:
                    self._discard_cancelled_head_locked(state)
                    now = time.monotonic()
                    self._prune_locked(state, now)

                    # Re-check error state for background jobs while waiting
                    if state.in_error_state and prio > PRIORITY_INTERACTIVE:
                        raise SourceInErrorStateError(
                            key,
                            state.error_reason or f"Source '{key}' is in error state.",
                            retry_after=max(60.0, state.blocked_until - now),
                        )

                    # Check active 429 cooldown (background uses the longer background hold-off
                    # so user interactive requests get clean, exclusive access first).
                    if prio > PRIORITY_INTERACTIVE:
                        cooldown_remaining = max(0.0, max(state.blocked_until, state.background_blocked_until) - now)
                        if cooldown_remaining > 0:
                            raise RateLimitError(key, retry_after=cooldown_remaining)
                    else:
                        cooldown_remaining = max(0.0, state.blocked_until - now)
                        if cooldown_remaining > 0:
                            cooldown_cap = (
                                max_wait if max_wait is not None else self.INTERACTIVE_MAX_COOLDOWN_WAIT
                            )
                            if cooldown_remaining > cooldown_cap:
                                raise RateLimitError(key, retry_after=cooldown_remaining)

                    # Wait until we are at the head of the priority queue
                    if state.queue[0] is not ticket:
                        if max_wait is not None and total_slept >= max_wait:
                            raise RateLimitError(key, retry_after=5.0)
                        wait_slice = 0.5 if max_wait is None else min(0.5, max(0.01, max_wait - total_slept))
                        t0 = time.monotonic()
                        state.cond.wait(timeout=wait_slice)
                        total_slept += max(0.0, time.monotonic() - t0)
                        continue

                    # We are at the head of the priority queue! Evaluate live limits.
                    # Re-read effective limits dynamically in case adaptive throttling adjusted them.
                    limits = self.get_effective_limits(key)
                    rpm = limits["rate_limit_requests_per_minute"]
                    min_interval = limits["rate_limit_min_interval_seconds"]

                    # Reserve interactive headroom when background polling runs
                    effective_rpm = rpm
                    if prio >= PRIORITY_POLLING and rpm >= 4:
                        reserved = max(1, int(rpm * 0.2))
                        effective_rpm = max(1, rpm - reserved)

                    wait_needed = cooldown_remaining

                    if min_interval > 0 and state.last_request_time is not None:
                        spacing_wait = (state.last_request_time + min_interval) - now
                        if spacing_wait > wait_needed:
                            wait_needed = spacing_wait

                    if effective_rpm > 0 and len(state.timestamps) >= effective_rpm:
                        oldest = state.timestamps[0]
                        window_wait = (oldest + self.WINDOW_SECONDS) - now
                        if window_wait > wait_needed:
                            wait_needed = window_wait

                    combined_wait = max(wait_needed, remaining_polite_delay)
                    if max_wait is not None and (total_slept + combined_wait) > max_wait:
                        raise RateLimitError(key, retry_after=combined_wait)

                    if combined_wait <= 0:
                        # Slot ready immediately: dequeue, record timestamp, mark in-flight
                        heapq.heappop(state.queue)
                        if owns_dedup_key and dedup_key:
                            state.queued_keys.pop(dedup_key, None)
                        if dedup_key:
                            state.in_flight_keys.add(dedup_key)
                        state.timestamps.append(now)
                        state.last_request_time = now
                        # When a user performs an interactive request, hold background jobs off briefly
                        # so Lookup -> Add -> initial fetch doesn't collide with background traffic.
                        if prio == PRIORITY_INTERACTIVE:
                            state.background_blocked_until = max(
                                state.background_blocked_until,
                                now + self.INTERACTIVE_BACKGROUND_HOLD_SECONDS,
                            )
                        state.cond.notify_all()
                        return total_slept

                    if wait_needed <= 0 and remaining_polite_delay > 0:
                        # Only polite random jitter needed: dequeue and reserve target slot,
                        # then call time.sleep() once outside the lock.
                        heapq.heappop(state.queue)
                        if owns_dedup_key and dedup_key:
                            state.queued_keys.pop(dedup_key, None)
                        if dedup_key:
                            state.in_flight_keys.add(dedup_key)
                        target_time = now + remaining_polite_delay
                        state.timestamps.append(target_time)
                        state.last_request_time = target_time
                        if prio == PRIORITY_INTERACTIVE:
                            state.background_blocked_until = max(
                                state.background_blocked_until,
                                target_time + self.INTERACTIVE_BACKGROUND_HOLD_SECONDS,
                            )
                        sleep_for = remaining_polite_delay
                        remaining_polite_delay = 0.0
                        state.cond.notify_all()
                        break

                    # Wait on the condition variable so higher-priority arrivals or resets wake immediately
                    t0 = time.monotonic()
                    state.cond.wait(timeout=wait_needed)
                    elapsed = max(0.0, time.monotonic() - t0)
                    total_slept += elapsed
                    remaining_polite_delay = max(0.0, remaining_polite_delay - elapsed)

            except Exception:
                # Remove cancelled ticket cleanly from queue
                ticket.cancelled = True
                if owns_dedup_key and dedup_key and state.queued_keys.get(dedup_key) is ticket:
                    state.queued_keys.pop(dedup_key, None)
                self._discard_cancelled_head_locked(state)
                state.cond.notify_all()
                raise

        # Perform single polite jitter sleep outside the lock
        time.sleep(sleep_for)
        total_slept += sleep_for

        # Re-check if another thread triggered a 429 cooldown while we slept
        with state.lock:
            now_check = time.monotonic()
            if state.blocked_until > now_check:
                rem = state.blocked_until - now_check
                if prio > PRIORITY_INTERACTIVE or rem > (
                    max_wait if max_wait is not None else self.INTERACTIVE_MAX_COOLDOWN_WAIT
                ):
                    if dedup_key:
                        state.in_flight_keys.discard(dedup_key)
                    raise RateLimitError(key, retry_after=rem)

        return total_slept


# Process-wide singleton instance
rate_limiter = SourceRateLimiter()
