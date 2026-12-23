import os
import logging
import json
import pkgutil
import importlib
import inspect
import stat
import threading
import time
from typing import Optional, List, Dict
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import text
from sqlalchemy.sql import func
from .core_logic import SourceManager, BaseSource
from .database import Story, Chapter, Source, SessionLocal, init_db, engine, DownloadHistory
from .config import config_manager
from .notifications import NotificationManager
from .library_manager import LibraryManager
from .rate_limiter import rate_limiter, RateLimitError, resolve_source_key
import os
import shutil
import glob
from pathlib import Path
import hashlib
import requests
import urllib.parse
from bs4 import BeautifulSoup

# Configure logging
logger = logging.getLogger(__name__)


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalizes a datetime to naive UTC for safe comparison with SQLite timestamps."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _get_config_float(key: str, default: float) -> float:
    val = config_manager.get(key, default)
    try:
        return float(val)
    except (TypeError, ValueError):
        return float(default)


def get_story_polling_policy(
    story: Story,
    latest_chapter_date: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> Dict:
    """
    Computes the automatic polling tier, effective interval, and whether the story
    is currently due for an automatic update check.

    Tiers:
    - paused: Story monitoring is disabled (is_monitored == False)
    - completed: Story publication_status is Completed/Complete
    - dormant: Dropped/Stub status, or no updates for >= dormant_after_days
    - stale: Hiatus status, or no updates for >= stale_after_days
    - active: Ongoing/Unknown story updated recently
    """
    now_utc = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)

    if not getattr(story, 'is_monitored', True):
        return {
            "should_check": False,
            "tier": "paused",
            "interval_hours": 0.0,
            "next_check_at": None,
            "last_activity": _to_naive_utc(latest_chapter_date) or _to_naive_utc(getattr(story, 'last_updated', None)),
            "reason": "Monitoring paused",
        }

    pub_status = (getattr(story, 'publication_status', None) or 'Unknown').strip().lower()
    last_activity = _to_naive_utc(latest_chapter_date) or _to_naive_utc(getattr(story, 'last_updated', None))
    days_since_activity = (
        max(0.0, (now_utc - last_activity).total_seconds() / 86400.0)
        if last_activity is not None
        else None
    )

    base_interval = max(0.0, _get_config_float("update_interval_hours", 1.0))
    completed_interval = max(0.0, _get_config_float("completed_check_interval_hours", 168.0))
    stale_days = max(0.0, _get_config_float("stale_after_days", 30.0))
    stale_interval = max(0.0, _get_config_float("stale_check_interval_hours", 48.0))
    dormant_days = max(0.0, _get_config_float("dormant_after_days", 180.0))
    dormant_interval = max(0.0, _get_config_float("dormant_check_interval_hours", 168.0))

    if pub_status in ("completed", "complete"):
        tier = "completed"
        interval_hours = completed_interval
    elif pub_status in ("dropped", "stub"):
        tier = "dormant"
        interval_hours = dormant_interval
    elif dormant_days > 0 and days_since_activity is not None and days_since_activity >= dormant_days:
        tier = "dormant"
        interval_hours = dormant_interval
    elif pub_status == "hiatus" or (
        stale_days > 0 and days_since_activity is not None and days_since_activity >= stale_days
    ):
        tier = "stale"
        interval_hours = stale_interval
    else:
        tier = "active"
        interval_hours = base_interval

    if interval_hours <= 0:
        return {
            "should_check": False,
            "tier": tier,
            "interval_hours": 0.0,
            "next_check_at": None,
            "last_activity": last_activity,
            "reason": f"{tier.title()} (auto-polling disabled)",
        }

    last_checked = _to_naive_utc(getattr(story, 'last_checked', None))
    if last_checked is None:
        return {
            "should_check": True,
            "tier": tier,
            "interval_hours": interval_hours,
            "next_check_at": now_utc,
            "last_activity": last_activity,
            "reason": f"{tier.title()} (never checked)",
        }

    interval_seconds = interval_hours * 3600.0
    # Allow small tolerance (5% capped at 5 min) so regular APScheduler ticks
    # don't skip active stories due to a few seconds of execution drift.
    grace_seconds = min(interval_seconds * 0.05, 300.0)
    elapsed_seconds = (now_utc - last_checked).total_seconds()
    next_check_at = last_checked + timedelta(seconds=interval_seconds)
    should_check = elapsed_seconds >= (interval_seconds - grace_seconds)

    return {
        "should_check": should_check,
        "tier": tier,
        "interval_hours": interval_hours,
        "next_check_at": next_check_at,
        "last_activity": last_activity,
        "reason": f"{tier.title()} (due)" if should_check else f"{tier.title()} (checked recently)",
    }

class StoryManager:
    def __init__(self):
        """
        Initializes the StoryManager.
        Ensures the database is ready and registers providers.
        """
        # Ensure database tables exist
        init_db()

        self.source_manager = SourceManager()
        self.notification_manager = NotificationManager()
        self.library_manager = LibraryManager()
        self._metadata_cache: Dict[str, tuple] = {}
        self._metadata_cache_lock = threading.Lock()
        self._metadata_cache_ttl = 120.0  # 2 minutes: avoids Lookup -> Add duplicate fetches
        rate_limiter.set_callbacks(
            on_persist=self._persist_source_adaptive_state,
            on_error_state=self._handle_source_error_state,
        )
        self.reload_providers()
        logger.info("StoryManager initialized and providers registered.")

    def clear_metadata_cache(self):
        """Clears the short-lived lookup->add metadata cache."""
        with self._metadata_cache_lock:
            self._metadata_cache.clear()

    def _safe_normalize_story_url(self, provider: BaseSource, url: str) -> str:
        norm_fn = getattr(provider, 'normalize_story_url', None)
        if callable(norm_fn):
            try:
                norm = norm_fn(url)
                if isinstance(norm, str) and norm:
                    return norm
            except Exception:
                pass
        return url

    def _get_cached_metadata(self, canonical_url: str) -> Optional[Dict]:
        now = time.monotonic()
        with self._metadata_cache_lock:
            entry = self._metadata_cache.get(canonical_url)
            if entry and (now - entry[0]) <= self._metadata_cache_ttl:
                return dict(entry[1])
            if entry:
                self._metadata_cache.pop(canonical_url, None)
        return None

    def _set_cached_metadata(self, canonical_url: str, metadata: Dict):
        if not isinstance(metadata, dict):
            return
        with self._metadata_cache_lock:
            # Prune stale entries if cache grows
            if len(self._metadata_cache) > 100:
                now = time.monotonic()
                expired = [k for k, (ts, _) in self._metadata_cache.items() if (now - ts) > self._metadata_cache_ttl]
                for k in expired:
                    self._metadata_cache.pop(k, None)
            self._metadata_cache[canonical_url] = (time.monotonic(), dict(metadata))

    def lookup_metadata(self, url: str, provider_key: Optional[str] = None) -> Dict:
        """
        Looks up story metadata for a URL (canonicalizing the URL and caching the
        result briefly so a subsequent Add Story does not re-fetch the same page).
        """
        provider = None
        if provider_key:
            provider = self.source_manager.get_provider_by_key(provider_key)
        if not provider:
            provider = self.source_manager.get_provider_for_url(url)
        if not provider:
            raise ValueError(f"No provider found for URL: {url}")

        canonical_url = self._safe_normalize_story_url(provider, url)
        cached = self._get_cached_metadata(canonical_url)
        if cached is not None:
            logger.debug(f"Using cached lookup metadata for {canonical_url}")
            return cached

        metadata = provider.get_metadata(canonical_url)
        self._set_cached_metadata(canonical_url, metadata)
        return metadata

    def _persist_source_adaptive_state(self, source_key: str, adaptive_state: Dict):
        """Persists adaptive rate-limit state inside Source.config['_adaptive'] so it survives restarts."""
        session = SessionLocal()
        try:
            source = session.query(Source).filter(Source.key == source_key).first()
            if not source:
                return
            cfg = {}
            if source.config:
                try:
                    loaded = json.loads(source.config)
                    if isinstance(loaded, dict):
                        cfg = loaded
                except Exception:
                    cfg = {}
            if adaptive_state:
                cfg["_adaptive"] = adaptive_state
            else:
                cfg.pop("_adaptive", None)
            source.config = json.dumps(cfg) if cfg else None
            session.commit()
        except Exception as e:
            logger.debug(f"Could not persist adaptive state for '{source_key}': {e}")
            session.rollback()
        finally:
            session.close()

    def _handle_source_error_state(self, source_key: str, reason: str, status_dict: Dict):
        """Logs a system error and notifies the user (email/webhook) when a source enters Error State."""
        session = SessionLocal()
        source_name = source_key
        try:
            source = session.query(Source).filter(Source.key == source_key).first()
            if source:
                source_name = source.name
            history = DownloadHistory(
                event_type='error',
                status='failed',
                details=f"Source '{source_name}' entered Error State: {reason}",
            )
            session.add(history)
            session.commit()
        except Exception as e:
            logger.error(f"Failed to log source error state for '{source_key}': {e}")
            session.rollback()
        finally:
            session.close()

        try:
            self.notification_manager.dispatch('on_source_error', {
                'source_key': source_key,
                'source_name': source_name,
                'alert_title': 'Rate Limit Error State',
                'error': reason,
                'message': (
                    f"{reason}\n\n"
                    f"Current adapted limits: {status_dict.get('rate_limit_requests_per_minute')} req/min, "
                    f"{status_dict.get('rate_limit_min_interval_seconds')}s spacing.\n"
                    f"Visit the Sources page in Scrollarr to inspect or reset this source."
                ),
            })
        except Exception as e:
            logger.error(f"Failed to dispatch source error notification for '{source_key}': {e}")

    def reload_providers(self):
        """
        Reloads providers from the database and discovers new ones dynamically.
        """
        self.source_manager.clear_providers()
        session = SessionLocal()

        try:
            # Fetch all sources from DB
            all_sources_db = session.query(Source).all()
            sources_map = {s.key: s for s in all_sources_db}

            # Dynamic discovery
            import scrollarr.sources

            package = scrollarr.sources
            # Use pkgutil to iterate modules in the package path

            discovered_providers = []

            for _, name, _ in pkgutil.iter_modules(package.__path__):
                if name == 'templates': # Skip templates directory
                    continue

                full_name = f"scrollarr.sources.{name}"
                try:
                    module = importlib.import_module(full_name)

                    for attribute_name in dir(module):
                        attribute = getattr(module, attribute_name)

                        if inspect.isclass(attribute) and issubclass(attribute, BaseSource):
                            # Skip BaseSource itself
                            if attribute is BaseSource:
                                continue

                            # Skip if imported (not defined in this module)
                            if attribute.__module__ != module.__name__:
                                continue

                            # Instantiate
                            try:
                                provider_instance = attribute()
                                # Check if it has a key
                                if not getattr(provider_instance, 'key', None):
                                    logger.warning(f"Provider {attribute_name} in {name} has no key. Skipping.")
                                    continue

                                discovered_providers.append(provider_instance)
                            except Exception as e:
                                logger.error(f"Failed to instantiate provider {attribute_name}: {e}")

                except Exception as e:
                    logger.error(f"Failed to import module {name}: {e}")

            registered_count = 0
            for provider_instance in discovered_providers:
                key = provider_instance.key

                # Check against DB
                if key in sources_map:
                    source_record = sources_map[key]
                    eff_mode = source_record.effective_mode
                    provider_instance.is_enabled = (eff_mode != 'disabled')
                    provider_instance.mode = eff_mode

                    # Apply config
                    if source_record.config:
                        try:
                            config_data = json.loads(source_record.config)
                            provider_instance.set_config(config_data)
                            rate_limiter.configure_source(key, config_data)
                        except Exception as e:
                            logger.error(f"Failed to load config for {key}: {e}")
                    else:
                        rate_limiter.configure_source(key, None)
                else:
                    # New source found! Add to DB.
                    logger.info(f"New source discovered: {provider_instance.name} ({key})")

                    # Force disabled by default for new installs
                    is_enabled_default = False

                    new_source = Source(
                        name=provider_instance.name,
                        key=key,
                        is_enabled=is_enabled_default,
                        mode='disabled',
                    )
                    session.add(new_source)
                    # Use default enabled state for instance too
                    provider_instance.is_enabled = is_enabled_default
                    provider_instance.mode = 'disabled'

                    try:
                        session.commit()
                        # Add to our local map to avoid duplicates if iterating multiple times (not the case here)
                        sources_map[key] = new_source
                    except Exception as e:
                        logger.error(f"Failed to save new source {key} to DB: {e}")
                        session.rollback()
                        continue

                self.source_manager.register_provider(provider_instance)
                registered_count += 1

            logger.info(f"Reloaded providers. {registered_count} providers registered.")
        except Exception as e:
            logger.error(f"Error reloading providers: {e}")
            session.rollback()
        finally:
            session.close()

    def search(self, query: str, provider_key: Optional[str] = None) -> List[Dict]:
        """
        Searches for stories using enabled providers.
        """
        results = []
        for provider in self.source_manager.providers:
            # Check enabled state
            if not getattr(provider, 'is_enabled', True):
                continue

            # Check if this provider matches the requested key
            p_key = getattr(provider, 'key', None)
            if provider_key and p_key and p_key != provider_key:
                continue

            try:
                # Add provider name to results if not present (handled by provider usually)
                provider_results = provider.search(query)
                results.extend(provider_results)
            except Exception as e:
                logger.error(f"Search failed for provider {p_key}: {e}")

        return results

    def add_story(self, url: str, profile_id: Optional[int] = None, provider_key: Optional[str] = None) -> int:
        """
        Adds a story to the database from the given URL.
        Fetches metadata and chapter list.
        Returns the story ID.
        """
        logger.info(f"Adding story from URL: {url} with provider {provider_key}")

        provider = None
        if provider_key:
            provider = self.source_manager.get_provider_by_key(provider_key)

        if not provider:
            provider = self.source_manager.get_provider_for_url(url)

        if not provider:
            raise ValueError(f"No provider found for URL: {url}")

        canonical_url = self._safe_normalize_story_url(provider, url)
        resolved_provider_key = provider_key
        if not resolved_provider_key:
            p_key = getattr(provider, 'key', None)
            if isinstance(p_key, str) and p_key:
                resolved_provider_key = p_key

        metadata = self._get_cached_metadata(canonical_url)
        if metadata is None:
            metadata = provider.get_metadata(canonical_url)
            self._set_cached_metadata(canonical_url, metadata)
        else:
            logger.info(f"Reusing recent lookup metadata for {canonical_url} (saved 1 request).")

        chapters_data = provider.get_chapter_list(canonical_url, metadata=metadata)

        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.source_url == canonical_url).first()
            if not story and canonical_url != url:
                # Match an existing story previously stored under a chapter URL
                story = session.query(Story).filter(Story.source_url == url).first()
                if story:
                    story.source_url = canonical_url

            if not story:
                logger.info("Creating new story record.")
                story = Story(
                    title=metadata.get('title', 'Unknown'),
                    author=metadata.get('author', 'Unknown'),
                    source_url=canonical_url,
                    cover_path=metadata.get('cover_url'),
                    status='Monitoring',
                    description=metadata.get('description'),
                    tags=metadata.get('tags'),
                    rating=metadata.get('rating'),
                    language=metadata.get('language'),
                    publication_status=metadata.get('publication_status', 'Unknown'),
                    profile_id=profile_id if profile_id else 1, # Default to Standard (ID 1)
                    provider_name=resolved_provider_key
                )
                session.add(story)
                session.flush()
            else:
                logger.info("Updating existing story record.")
                story.title = metadata.get('title', story.title)
                story.author = metadata.get('author', story.author)
                story.cover_path = metadata.get('cover_url', story.cover_path)
                story.description = metadata.get('description', story.description)
                story.tags = metadata.get('tags', story.tags)
                story.rating = metadata.get('rating', story.rating)
                story.language = metadata.get('language', story.language)
                story.publication_status = metadata.get('publication_status', story.publication_status)
                if not story.provider_name and resolved_provider_key:
                    story.provider_name = resolved_provider_key

            # Handle chapters
            def safe_normalize(url):
                norm = provider.normalize_chapter_url(url)
                return norm if isinstance(norm, str) else url

            existing_urls = {safe_normalize(c.source_url): c for c in story.chapters}
            new_chapters_count = 0

            for i, chapter_data in enumerate(chapters_data):
                c_url = safe_normalize(chapter_data['url'])
                published_date = chapter_data.get('published_date')
                volume_title = chapter_data.get('volume_title')
                volume_number = chapter_data.get('volume_number', 1)
                idx = chapter_data.get('index', i + 1)

                tags_list = chapter_data.get('tags', [])
                tags_str = ','.join(tags_list) if tags_list else None

                if c_url not in existing_urls:
                    has_access = chapter_data.get('has_access', True)
                    new_chapter = Chapter(
                        title=chapter_data['title'],
                        source_url=c_url,
                        story_id=story.id,
                        index=idx,
                        status='pending' if has_access else 'locked',
                        published_date=published_date,
                        volume_title=volume_title,
                        volume_number=volume_number,
                        tags=tags_str
                    )
                    session.add(new_chapter)
                    if has_access:
                        new_chapters_count += 1
                else:
                    # Update index if needed
                    existing_chap = existing_urls[c_url]
                    if existing_chap.index != idx:
                        existing_chap.index = idx
                    # Update published_date if missing
                    if not existing_chap.published_date and published_date:
                        existing_chap.published_date = published_date
                    # Update volume info
                    if volume_title and existing_chap.volume_title != volume_title:
                         existing_chap.volume_title = volume_title
                    if volume_number and existing_chap.volume_number != volume_number:
                         existing_chap.volume_number = volume_number
                    # Update tags
                    if tags_str and existing_chap.tags != tags_str:
                         existing_chap.tags = tags_str
                    
                    # Update status based on access changes
                    has_access = chapter_data.get('has_access', True)
                    if has_access:
                        if existing_chap.status == 'locked':
                            existing_chap.status = 'pending'
                            new_chapters_count += 1
                    else:
                        if existing_chap.status in ('pending', 'failed'):
                            existing_chap.status = 'locked'



            story.last_checked = func.now()
            if new_chapters_count > 0:
                story.last_updated = func.now()

            self._reindex_chapters(story.id, session)
            session.commit()
            logger.info(f"Story '{story.title}' processed. Added {new_chapters_count} new chapters.")

            # Save metadata
            self.save_metadata(story)

            return story.id

        except Exception as e:
            session.rollback()
            logger.error(f"Error adding story: {e}")
            raise e
        finally:
            session.close()

    def _parse_generic_clipped_page(self, url: str, html_content: str, provider_key: Optional[str] = None) -> Dict:
        """Fallback parser for user-clipped pages from sites without a custom clipper hook."""
        soup = BeautifulSoup(html_content, 'html.parser')

        doc_title = soup.title.get_text(strip=True) if soup.title else ''
        og_title = soup.find('meta', property='og:title')
        og_title_val = og_title.get('content', '').strip() if og_title and og_title.get('content') else ''

        author = None
        meta_author = soup.find('meta', attrs={'name': 'author'})
        if meta_author and meta_author.get('content'):
            author = meta_author['content'].strip()
        if not author:
            rel_author = soup.find('a', rel='author')
            if rel_author:
                author = rel_author.get_text(strip=True)
        author = author or 'Unknown Author'

        cover_url = None
        og_img = soup.find('meta', property='og:image')
        if og_img and og_img.get('content'):
            cover_url = urllib.parse.urljoin(url, og_img['content'].strip())

        # Strip site-wide chrome/banners/nav before locating headings or chapter body
        for chrome in soup.select('header, nav, footer, aside, [role="banner"], [role="navigation"], [role="complementary"]'):
            chrome.decompose()

        content_root = None
        for selector in (
            'div#chapters div.userstuff',
            '.chapter-inner',
            '.chapter-content',
            '#chapter-content',
            '#chp_raw',
            '#storytext',
            '.entry-content',
            '.post-content',
            'article',
            'main',
            '#content',
        ):
            candidate = soup.select_one(selector)
            if candidate and candidate.get_text(strip=True):
                content_root = candidate
                break
        if content_root is None:
            content_root = soup.body or soup

        # Prefer heading inside main/content area rather than any site header
        title_tag = content_root.find('h1') or soup.find('h1') or content_root.find('h2')
        chapter_title = (
            (title_tag.get_text(strip=True) if title_tag else '')
            or og_title_val
            or doc_title
            or 'Clipped Chapter'
        )
        story_title = og_title_val or doc_title or chapter_title

        for tag in content_root(['script', 'style', 'nav', 'header', 'footer', 'aside', 'form', 'iframe', 'noscript']):
            tag.decompose()

        content_html = content_root.decode_contents().strip()
        if not content_html:
            raise ValueError("Could not extract readable content from the clipped page.")

        return {
            'page_type': 'chapter',
            'provider_key': provider_key or 'clipped',
            'story_url': url,
            'story_id_hint': None,
            'story_metadata': {
                'title': story_title,
                'author': author,
                'cover_url': cover_url,
            },
            'chapter': {
                'title': chapter_title,
                'url': url,
                'chapter_id_hint': None,
                'content': content_html,
                'published_date': None,
            },
            'chapters': [],
        }

    def clip_page(
        self,
        url: str,
        html_content: str,
        story_id: Optional[int] = None,
        story_url: Optional[str] = None,
        story_title: Optional[str] = None,
        author: Optional[str] = None,
        chapter_title: Optional[str] = None,
        profile_id: Optional[int] = None,
    ) -> Dict:
        """
        Ingests a single page (chapter or story overview) clipped directly from the user's browser.
        Matches an existing story by ID, canonical URL, or provider story ID (e.g. Royal Road fiction ID),
        creates the story if it doesn't exist yet, and stores the chapter content locally without
        making scraping requests back to the site.
        """
        if not url or not isinstance(url, str):
            raise ValueError("A valid page URL is required.")
        parsed_url = urllib.parse.urlparse(url.strip())
        if parsed_url.scheme not in ('http', 'https') or not parsed_url.netloc:
            raise ValueError("Page URL must be an http:// or https:// URL.")
        if not html_content or not isinstance(html_content, str) or not html_content.strip():
            raise ValueError("Page HTML content is required.")

        url = url.strip()
        provider = self.source_manager.get_provider_for_url(url)
        if not provider and story_url:
            provider = self.source_manager.get_provider_for_url(story_url.strip())

        parsed = None
        if provider:
            parse_fn = getattr(provider, 'parse_clipped_page', None)
            if callable(parse_fn):
                parsed = parse_fn(url, html_content)

        if parsed is None:
            p_key = getattr(provider, 'key', None) if provider else None
            parsed = self._parse_generic_clipped_page(url, html_content, provider_key=p_key)

        resolved_provider_key = parsed.get('provider_key') or (getattr(provider, 'key', None) if provider else None) or 'clipped'
        meta = dict(parsed.get('story_metadata') or {})

        # Apply optional caller overrides
        if story_url and story_url.strip():
            canonical_story_url = (
                self._safe_normalize_story_url(provider, story_url.strip())
                if provider else story_url.strip()
            )
        else:
            raw_story_url = parsed.get('story_url') or url
            canonical_story_url = (
                self._safe_normalize_story_url(provider, raw_story_url)
                if provider else raw_story_url
            )

        if story_title and story_title.strip():
            meta['title'] = story_title.strip()
        if author and author.strip():
            meta['author'] = author.strip()
        if parsed.get('chapter') and chapter_title and chapter_title.strip():
            parsed['chapter']['title'] = chapter_title.strip()

        def safe_norm_chapter(c_url: str) -> str:
            if provider:
                norm = provider.normalize_chapter_url(c_url)
                if isinstance(norm, str) and norm:
                    return norm
            return c_url

        extract_fid = getattr(provider, 'extract_fiction_id', None) if provider else None
        extract_cid = getattr(provider, 'extract_chapter_id', None) if provider else None
        story_id_hint = parsed.get('story_id_hint') or (extract_fid(canonical_story_url) if callable(extract_fid) else None)

        session = SessionLocal()
        try:
            story = None
            story_created = False

            # 1. Explicit story_id
            if story_id is not None:
                story = session.query(Story).filter(Story.id == story_id).first()
                if not story:
                    raise ValueError(f"Story with ID {story_id} not found.")

            # 2. Exact / trailing-slash canonical URL match
            if not story and canonical_story_url:
                candidates_urls = {
                    canonical_story_url,
                    canonical_story_url.rstrip('/'),
                    canonical_story_url.rstrip('/') + '/',
                }
                story = session.query(Story).filter(
                    (Story.source_url.in_(candidates_urls)) |
                    (Story.alternative_source_url.in_(candidates_urls))
                ).first()

            # 3. Provider fiction ID match (e.g. Royal Road /fiction/<id>/...)
            if not story and story_id_hint and callable(extract_fid):
                all_stories = session.query(Story).all()
                for s in all_stories:
                    if (s.source_url and extract_fid(s.source_url) == story_id_hint) or (
                        s.alternative_source_url and extract_fid(s.alternative_source_url) == story_id_hint
                    ):
                        story = s
                        break

            # 4. Existing chapter match fallback
            if not story and parsed.get('page_type') == 'chapter' and parsed.get('chapter'):
                chap_url_norm = safe_norm_chapter(parsed['chapter']['url'])
                chap_id_hint = parsed['chapter'].get('chapter_id_hint') or (
                    extract_cid(chap_url_norm) if callable(extract_cid) else None
                )
                existing_chap = session.query(Chapter).filter(
                    Chapter.source_url.in_([chap_url_norm, parsed['chapter']['url']])
                ).first()
                if not existing_chap and chap_id_hint and callable(extract_cid):
                    for c in session.query(Chapter).all():
                        if c.source_url and extract_cid(c.source_url) == chap_id_hint:
                            existing_chap = c
                            break
                if existing_chap:
                    story = existing_chap.story

            # 5. Create new Story if still not found
            if not story:
                story = Story(
                    title=meta.get('title') or 'Unknown Title',
                    author=meta.get('author') or 'Unknown Author',
                    source_url=canonical_story_url,
                    cover_path=meta.get('cover_url'),
                    status='Monitoring',
                    description=meta.get('description'),
                    tags=meta.get('tags'),
                    rating=meta.get('rating'),
                    language=meta.get('language') or 'English',
                    publication_status=meta.get('publication_status') or 'Unknown',
                    profile_id=profile_id if profile_id else 1,
                    provider_name=resolved_provider_key,
                )
                session.add(story)
                session.flush()
                story_created = True
                logger.info(f"Created new story '{story.title}' (ID: {story.id}) from clipped page.")
            else:
                # Enrich missing or generic metadata without clobbering good existing data
                placeholder_titles = {'', 'unknown', 'unknown title'}
                placeholder_authors = {'', 'unknown', 'unknown author'}
                if parsed.get('page_type') in ('story', 'chapters'):
                    if meta.get('title') and meta['title'].strip().lower() not in placeholder_titles:
                        story.title = meta['title']
                    if meta.get('author') and meta['author'].strip().lower() not in placeholder_authors:
                        story.author = meta['author']
                    if meta.get('description') and meta['description'] != 'No description available.':
                        story.description = meta['description']
                    if meta.get('cover_url'):
                        story.cover_path = meta['cover_url']
                    if meta.get('tags'):
                        story.tags = meta['tags']
                    if meta.get('rating'):
                        story.rating = meta['rating']
                    if meta.get('publication_status') and meta['publication_status'] != 'Unknown':
                        story.publication_status = meta['publication_status']
                else:
                    if (not story.title or story.title.strip().lower() in placeholder_titles or self._is_suspicious_title(story.title)) and meta.get('title'):
                        story.title = meta['title']
                    if (not story.author or story.author.strip().lower() in placeholder_authors) and meta.get('author'):
                        story.author = meta['author']
                    if not story.cover_path and meta.get('cover_url'):
                        story.cover_path = meta['cover_url']
                    if (not story.description or story.description == 'No description available.') and meta.get('description') and meta['description'] != 'No description available.':
                        story.description = meta['description']
                    if not story.tags and meta.get('tags'):
                        story.tags = meta['tags']
                    if not story.rating and meta.get('rating'):
                        story.rating = meta['rating']
                    if (not story.publication_status or story.publication_status == 'Unknown') and meta.get('publication_status') and meta['publication_status'] != 'Unknown':
                        story.publication_status = meta['publication_status']
                if not story.provider_name and resolved_provider_key:
                    story.provider_name = resolved_provider_key

            # Case A: Story overview page clipped (metadata + chapter table)
            if parsed.get('page_type') == 'story':
                chapters_data = parsed.get('chapters') or []
                existing_by_url = {safe_norm_chapter(c.source_url): c for c in story.chapters}
                existing_by_cid = {}
                if callable(extract_cid):
                    for c in story.chapters:
                        cid = extract_cid(c.source_url)
                        if cid:
                            existing_by_cid[cid] = c

                new_chapters_count = 0
                for i, ch_data in enumerate(chapters_data):
                    c_url = safe_norm_chapter(ch_data['url'])
                    cid = extract_cid(c_url) if callable(extract_cid) else None
                    existing_ch = existing_by_url.get(c_url) or (existing_by_cid.get(cid) if cid else None)
                    idx = ch_data.get('index', i + 1)
                    published_date = ch_data.get('published_date')
                    volume_title = ch_data.get('volume_title')
                    volume_number = ch_data.get('volume_number', 1)

                    if not existing_ch:
                        new_chap = Chapter(
                            title=ch_data['title'],
                            source_url=c_url,
                            story_id=story.id,
                            index=idx,
                            status='pending',
                            published_date=published_date,
                            volume_title=volume_title,
                            volume_number=volume_number,
                        )
                        session.add(new_chap)
                        existing_by_url[c_url] = new_chap
                        if cid:
                            existing_by_cid[cid] = new_chap
                        new_chapters_count += 1
                    else:
                        if ch_data.get('title'):
                            existing_ch.title = ch_data['title']
                        if not existing_ch.published_date and published_date:
                            existing_ch.published_date = published_date
                        if existing_ch.index != idx:
                            existing_ch.index = idx

                story.last_checked = func.now()
                if new_chapters_count > 0:
                    story.last_updated = func.now()

                if chapters_data:
                    self._reindex_chapters(story.id, session)
                session.commit()
                self.save_metadata(story)

                total_chapters = len(story.chapters)
                action_verb = "Added story" if story_created else "Updated story"
                return {
                    'page_type': 'story',
                    'story_id': story.id,
                    'story_title': story.title,
                    'story_url': story.source_url,
                    'story_created': story_created,
                    'chapters_added': new_chapters_count,
                    'total_chapters': total_chapters,
                    'message': f"{action_verb} '{story.title}' ({new_chapters_count} new chapters, {total_chapters} total).",
                }

            # Case A2: Multi-chapter page clipped (e.g. AO3 Entire Work ?view_full_work=true)
            if parsed.get('page_type') == 'chapters':
                chapters_data = parsed.get('chapters') or []
                if not chapters_data:
                    raise ValueError("Clipped page did not contain any chapter content.")

                existing_by_url = {safe_norm_chapter(c.source_url): c for c in story.chapters if c.source_url}
                existing_by_cid = {}
                if callable(extract_cid):
                    for c in story.chapters:
                        if c.source_url:
                            cid = extract_cid(c.source_url)
                            if cid:
                                existing_by_cid[cid] = c

                existing_indices = [c.index for c in story.chapters if c.index is not None]
                next_index = (max(existing_indices) + 1) if existing_indices else 1
                saved_count = 0
                created_count = 0

                for i, ch_info in enumerate(chapters_data):
                    ch_content = ch_info.get('content')
                    if not ch_content:
                        continue
                    c_url = safe_norm_chapter(ch_info['url'])
                    cid = ch_info.get('chapter_id_hint') or (extract_cid(c_url) if callable(extract_cid) else None)
                    chapter = existing_by_url.get(c_url) or (existing_by_cid.get(cid) if cid else None)

                    if chapter is None:
                        idx = ch_info.get('index') if not story.chapters else next_index
                        if idx is None:
                            idx = next_index
                        chapter = Chapter(
                            title=ch_info['title'],
                            source_url=c_url,
                            story_id=story.id,
                            index=idx,
                            volume_number=ch_info.get('volume_number', 1),
                            status='downloaded',
                            is_downloaded=True,
                            published_date=ch_info.get('published_date'),
                        )
                        session.add(chapter)
                        session.flush()
                        existing_by_url[c_url] = chapter
                        if cid:
                            existing_by_cid[cid] = chapter
                        next_index = max(next_index, idx) + 1
                        created_count += 1
                    else:
                        if ch_info.get('title'):
                            chapter.title = ch_info['title']

                    filepath = self.library_manager.get_chapter_absolute_path(story, chapter)
                    self.library_manager.ensure_directories(filepath.parent)
                    processed = self._process_chapter_images(ch_content, story, filepath)
                    with open(filepath, 'w', encoding='utf-8') as f:
                        f.write(processed)

                    chapter.local_path = str(filepath)
                    chapter.is_downloaded = True
                    chapter.status = 'downloaded'
                    session.add(DownloadHistory(
                        chapter_id=chapter.id,
                        story_id=story.id,
                        status='downloaded',
                        event_type='download',
                        details='Clipped via Send to Scrollarr (Full Work)',
                    ))
                    saved_count += 1

                story.last_updated = func.now()
                story.last_checked = func.now()
                session.commit()
                self.save_metadata(story)

                action_verb = "Created" if story_created else "Updated"
                return {
                    'page_type': 'chapters',
                    'story_id': story.id,
                    'story_title': story.title,
                    'story_url': story.source_url,
                    'story_created': story_created,
                    'chapters_saved': saved_count,
                    'chapters_created': created_count,
                    'message': f"{action_verb} '{story.title}' and saved {saved_count} chapters.",
                }

            # Case B: Single chapter page clipped
            ch_info = parsed.get('chapter')
            if not ch_info or not ch_info.get('content'):
                raise ValueError("Clipped page did not contain chapter content.")

            c_url = safe_norm_chapter(ch_info['url'])
            cid = ch_info.get('chapter_id_hint') or (extract_cid(c_url) if callable(extract_cid) else None)

            chapter = None
            for existing_c in story.chapters:
                if safe_norm_chapter(existing_c.source_url) == c_url or existing_c.source_url == ch_info['url']:
                    chapter = existing_c
                    break
                if cid and callable(extract_cid) and extract_cid(existing_c.source_url) == cid:
                    chapter = existing_c
                    break

            chapter_created = False
            if chapter is None:
                existing_indices = [c.index for c in story.chapters if c.index is not None]
                next_index = (max(existing_indices) + 1) if existing_indices else 1
                last_vol = 1
                if story.chapters:
                    sorted_chaps = sorted(story.chapters, key=lambda c: c.index if c.index is not None else -1)
                    last_vol = sorted_chaps[-1].volume_number or 1

                chapter = Chapter(
                    title=ch_info['title'],
                    source_url=c_url,
                    story_id=story.id,
                    index=next_index,
                    volume_number=last_vol,
                    status='downloaded',
                    is_downloaded=True,
                    published_date=ch_info.get('published_date'),
                )
                session.add(chapter)
                session.flush()
                chapter_created = True
            else:
                if ch_info.get('title'):
                    chapter.title = ch_info['title']
                if not chapter.published_date and ch_info.get('published_date'):
                    chapter.published_date = ch_info['published_date']
                if chapter.index is None:
                    existing_indices = [c.index for c in story.chapters if c.index is not None]
                    chapter.index = (max(existing_indices) + 1) if existing_indices else 1

            filepath = self.library_manager.get_chapter_absolute_path(story, chapter)
            self.library_manager.ensure_directories(filepath.parent)

            content = self._process_chapter_images(ch_info['content'], story, filepath)
            with open(filepath, 'w', encoding='utf-8') as f:
                f.write(content)

            chapter.local_path = str(filepath)
            chapter.is_downloaded = True
            chapter.status = 'downloaded'
            story.last_updated = func.now()

            history = DownloadHistory(
                chapter_id=chapter.id,
                story_id=story.id,
                status='downloaded',
                event_type='download',
                details='Clipped via Send to Scrollarr',
            )
            session.add(history)
            session.commit()
            self.save_metadata(story)

            if story_created:
                msg = f"Created '{story.title}' and saved '{chapter.title}'."
            elif chapter_created:
                msg = f"Added '{chapter.title}' to '{story.title}'."
            else:
                msg = f"Saved content for '{chapter.title}' in '{story.title}'."

            return {
                'page_type': 'chapter',
                'story_id': story.id,
                'story_title': story.title,
                'story_url': story.source_url,
                'story_created': story_created,
                'chapter_id': chapter.id,
                'chapter_title': chapter.title,
                'chapter_index': chapter.index,
                'chapter_created': chapter_created,
                'message': msg,
            }

        except Exception as e:
            session.rollback()
            logger.error(f"Error clipping page {url}: {e}")
            raise e
        finally:
            session.close()

    def get_pending_chapters(self):
        """
        Returns all chapters marked as 'pending' across all monitored stories.
        """
        session = SessionLocal()
        try:
            chapters = session.query(Chapter).join(Story).options(joinedload(Chapter.story)).filter(
                Story.is_monitored == True,
                Chapter.status == 'pending'
            ).all()
            session.expunge_all()
            return chapters
        finally:
            session.close()

    def save_metadata(self, story):
        """
        Saves story metadata and chapter status to a JSON file.
        """
        try:
            # Construct story metadata
            story_data = {
                'id': story.id,
                'title': story.title,
                'author': story.author,
                'source_url': story.source_url,
                'provider_name': story.provider_name,
                'status': story.status,
                'description': story.description,
                'tags': story.tags,
                'rating': story.rating,
                'language': story.language,
                'publication_status': story.publication_status,
                'profile_id': story.profile_id,
                'last_updated': story.last_updated.isoformat() if story.last_updated else None,
                'last_checked': story.last_checked.isoformat() if story.last_checked else None,
                'chapters': []
            }

            story_path = self.library_manager.get_story_path(story)

            # Add chapters
            if story.chapters:
                sorted_chapters = sorted(story.chapters, key=lambda c: c.index if c.index is not None else -1)
                for chapter in sorted_chapters:
                    local_path_rel = None
                    if chapter.local_path:
                        try:
                            # Try to make path relative to story folder
                            abs_path = Path(chapter.local_path).resolve()
                            story_abs_path = story_path.resolve()
                            if str(abs_path).startswith(str(story_abs_path)):
                                local_path_rel = str(abs_path.relative_to(story_abs_path))
                            else:
                                local_path_rel = chapter.local_path # Keep absolute if outside
                        except Exception:
                            local_path_rel = chapter.local_path

                    story_data['chapters'].append({
                        'index': chapter.index,
                        'title': chapter.title,
                        'url': chapter.source_url,
                        'status': chapter.status,
                        'is_downloaded': chapter.is_downloaded,
                        'local_path': local_path_rel,
                        'volume_number': chapter.volume_number,
                        'volume_title': chapter.volume_title,
                        'published_date': chapter.published_date.isoformat() if chapter.published_date else None,
                        'tags': chapter.tags
                    })

            # Get path
            metadata_path = self.library_manager.get_metadata_absolute_path(story)
            self.library_manager.ensure_directories(metadata_path.parent)

            # Write file
            with open(metadata_path, 'w', encoding='utf-8') as f:
                json.dump(story_data, f, indent=4, ensure_ascii=False)

            logger.debug(f"Saved metadata for story {story.id} to {metadata_path}")

        except Exception as e:
            logger.error(f"Failed to save metadata for story {story.id}: {e}")

    def _reindex_chapters(self, story_id: int, session):
        """
        Re-indexes all chapters for a story.
        This resolves any duplicate indices or ordering issues by using parsed indices
        from URLs or titles, then falling back to published dates.
        """
        from .database import Chapter
        import re
        session.flush() # Ensure all pending chapters are flushed so query returns them
        chapters = session.query(Chapter).filter(Chapter.story_id == story_id).all()
        
        # Sort by published_date ASC. Strip timezone for comparison to avoid naive/aware mismatch
        def get_sort_key(c):
            d = c.published_date
            if d is None:
                return datetime.min
            if d.tzinfo is not None:
                d = d.replace(tzinfo=None)
            return d

        def get_numeric_index(c) -> float:
            if not c.source_url:
                return float('inf')
            # Try to parse from URL first (e.g. FFN: /s/story_id/chapter_number)
            match = re.search(r'/s/\d+/(\d+)', c.source_url)
            if match:
                return float(match.group(1))
            
            # Try to parse from title (e.g. Chapter 5)
            if c.title:
                title_match = re.search(r'(?:Chapter|Ch\.?|Volume\s+\d+\s+Chapter)\s*(\d+)', c.title, re.IGNORECASE)
                if title_match:
                    return float(title_match.group(1))
            
            return float('inf')

        chapters.sort(key=lambda c: (
            get_numeric_index(c),
            get_sort_key(c),
            c.id
        ))
        
        for idx, chapter in enumerate(chapters):
            new_idx = idx + 1
            if chapter.index != new_idx:
                chapter.index = new_idx


    def _get_last_chapter_info(self, story):
        """Helper to extract last chapter info for optimization."""
        if not story.chapters:
            return None

        sorted_chapters = sorted(story.chapters, key=lambda c: c.index if c.index is not None else -1, reverse=True)
        if sorted_chapters:
            lc = sorted_chapters[0]
            return {
                'url': lc.source_url,
                'title': lc.title,
                'volume_title': lc.volume_title,
                'volume_number': lc.volume_number,
                'index': lc.index
            }
        return None

    def list_stories(self):
        """
        Lists all stories in the database with their download progress.
        Returns a list of dictionaries.
        """
        session = SessionLocal()
        try:
            stories = session.query(Story).all()
            result = []
            for story in stories:
                total = len(story.chapters)
                downloaded = sum(1 for c in story.chapters if c.is_downloaded)
                result.append({
                    'id': story.id,
                    'title': story.title,
                    'author': story.author,
                    'downloaded': downloaded,
                    'total': total
                })
            return result
        finally:
            session.close()

    def compile_story(self, story_id: int):
        """
        Compiles the story into an EPUB file.
        Returns the path of the generated EPUB.
        """
        # Delegate to EbookBuilder
        from .ebook_builder import EbookBuilder
        builder = EbookBuilder()
        return builder.compile_full_story(story_id)

    def update_library(self):
        """
        Iterates through all stories in the database.
        For each story, fetches the current list of chapters from the web.
        Compares the web list to the database list.
        Creates a new Chapter record with status='pending' for any URL that does not exist in the database.
        """
        logger.info("Starting library update...")
        session = SessionLocal()
        try:
            # Iterate through all stories
            stories = session.query(Story).all()

            for story in stories:
                try:
                    logger.info(f"Checking updates for story: {story.title}")

                    provider = None
                    if story.provider_name:
                        provider = self.source_manager.get_provider_by_key(story.provider_name)

                    if not provider:
                        provider = self.source_manager.get_provider_for_url(story.source_url)

                    if not provider:
                        logger.warning(f"No provider found for story: {story.title} ({story.source_url})")
                        continue

                    # Fast lightweight feed-based update check (e.g. Royal Road RSS)
                    if self._try_feed_update(story, provider, session) is not None:
                        continue

                    # Fetch metadata and update story
                    try:
                        metadata = provider.get_metadata(story.source_url)
                        story.title = metadata.get('title', story.title)
                        story.author = metadata.get('author', story.author)
                        story.cover_path = metadata.get('cover_url', story.cover_path)
                        story.description = metadata.get('description', story.description)
                        story.tags = metadata.get('tags', story.tags)
                        story.rating = metadata.get('rating', story.rating)
                        story.language = metadata.get('language', story.language)
                        story.publication_status = metadata.get('publication_status', story.publication_status)
                    except Exception as meta_err:
                        logger.warning(f"Failed to update metadata for {story.title}: {meta_err}")

                    # Determine last chapter for optimization
                    last_chapter = self._get_last_chapter_info(story)

                    # Get existing chapters from DB
                    def safe_normalize(url):
                        norm = provider.normalize_chapter_url(url)
                        return norm if isinstance(norm, str) else url

                    existing_chapter_urls = {safe_normalize(c.source_url) for c in story.chapters}

                    # Fetch current chapters from source
                    remote_chapters = provider.get_chapter_list(story.source_url, last_chapter=last_chapter, existing_urls=existing_chapter_urls)

                    new_chapters_count = 0
                    for i, chap_data in enumerate(remote_chapters):
                        published_date = chap_data.get('published_date')
                        volume_title = chap_data.get('volume_title')
                        volume_number = chap_data.get('volume_number', 1)
                        idx = chap_data.get('index', i + 1)

                        tags_list = chap_data.get('tags', [])
                        tags_str = ','.join(tags_list) if tags_list else None

                        normalized_url = safe_normalize(chap_data['url'])
                        if normalized_url not in existing_chapter_urls:
                            has_access = chap_data.get('has_access', True)
                            new_chapter = Chapter(
                                title=chap_data['title'],
                                source_url=normalized_url,
                                story_id=story.id,
                                index=idx,
                                status='pending' if has_access else 'locked',
                                published_date=published_date,
                                volume_title=volume_title,
                                volume_number=volume_number,
                                tags=tags_str
                            )
                            session.add(new_chapter)
                            if has_access:
                                new_chapters_count += 1
                        else:
                             # Update date for existing chapters if missing
                             for ec in story.chapters:
                                 if ec.source_url == chap_data['url']:
                                     if not ec.published_date and published_date:
                                         ec.published_date = published_date
                                     # Update index
                                     if ec.index != idx:
                                         ec.index = idx
                                     if volume_title and ec.volume_title != volume_title:
                                         ec.volume_title = volume_title
                                     if volume_number and ec.volume_number != volume_number:
                                         ec.volume_number = volume_number
                                     if tags_str and ec.tags != tags_str:
                                         ec.tags = tags_str
                                     
                                     # Transition from locked to pending if access granted now, or pending/failed to locked if access revoked
                                     has_access = chap_data.get('has_access', True)
                                     if has_access:
                                         if ec.status == 'locked':
                                             ec.status = 'pending'
                                             new_chapters_count += 1
                                     else:
                                         if ec.status in ('pending', 'failed'):
                                             ec.status = 'locked'
                                     break


                    story.last_checked = func.now()
                    if new_chapters_count > 0:
                        story.last_updated = func.now()
                        logger.info(f"Found {new_chapters_count} new chapters for '{story.title}'")

                        # Notify
                        self.notification_manager.dispatch('on_new_chapters', {
                            'story_title': story.title,
                            'new_chapters_count': new_chapters_count,
                            'story_id': story.id
                        })
                    else:
                        logger.info(f"No new chapters for '{story.title}'")

                    self._reindex_chapters(story.id, session)
                    session.commit()

                    # Save metadata
                    self.save_metadata(story)

                except Exception as e:
                    logger.error(f"Error updating story '{story.title}': {e}")
                    session.rollback()

            logger.info("Library update completed.")

        except Exception as e:
            logger.error(f"Critical error during library update: {e}")
        finally:
            session.close()

    def download_missing_chapters(self, story_id: int):
        """
        Downloads content for all chapters of the story that are not yet downloaded.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found.")

            logger.info(f"Checking missing chapters for '{story.title}'...")

            # Get provider again
            provider = self.source_manager.get_provider_for_url(story.source_url)
            if not provider:
                 raise ValueError(f"Provider not found for story URL: {story.source_url}")

            missing_chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id,
                Chapter.is_downloaded == False,
                Chapter.status != 'locked'
            ).all()

            if not missing_chapters:
                logger.info("No missing chapters to download.")
                return

            logger.info(f"Found {len(missing_chapters)} chapters to download.")

            with rate_limiter.download_context():
                for chapter in missing_chapters:
                    logger.info(f"Downloading chapter: {chapter.title}")
                    try:
                        content = provider.get_chapter_content(chapter.source_url)

                        # Determine path using LibraryManager
                        filepath = self.library_manager.get_chapter_absolute_path(story, chapter)
                        self.library_manager.ensure_directories(filepath.parent)

                        # Process images
                        content = self._process_chapter_images(content, story, filepath)

                        with open(filepath, 'w', encoding='utf-8') as f:
                            f.write(content)

                        chapter.local_path = str(filepath)
                        chapter.is_downloaded = True
                        chapter.status = 'downloaded'
                        session.commit() # Commit after each chapter to save progress

                    except RateLimitError as rle:
                        logger.warning(
                            f"Rate limit hit downloading '{chapter.title}': {rle}. "
                            f"Leaving remaining chapters pending."
                        )
                        session.rollback()
                        break

                    except Exception as e:
                        logger.error(f"Failed to download chapter {chapter.title}: {e}")
                        chapter.status = 'failed'
                        session.commit()
                        # Optionally continue to next chapter or break

            # Save metadata
            self.save_metadata(story)

        finally:
            session.close()

    def _process_chapter_images(self, content: str, story: Story, chapter_path: Path) -> str:
        """
        Internal method to find, download, and update images in chapter content.
        """
        try:
            soup = BeautifulSoup(content, 'html.parser')
            images = soup.find_all('img')
            if images:
                images_dir = self.library_manager.get_images_dir(story)
                self.library_manager.ensure_directories(images_dir)

                modified = False
                for img in images:
                    src = img.get('src')
                    if not src:
                        continue

                    # Handle lazy-loaded or proxied images
                    data_url = img.get('data-url')
                    if data_url and data_url.startswith('http'):
                        src = data_url
                    elif 'proxy' in src:
                        parsed_src = urllib.parse.urlparse(src)
                        query_params = urllib.parse.parse_qs(parsed_src.query)
                        if 'image' in query_params:
                            extracted_src = query_params['image'][0]
                            if extracted_src.startswith('http'):
                                src = extracted_src

                    # Check if src is absolute URL, otherwise try to make it absolute
                    if not src.startswith('http'):
                        src = urllib.parse.urljoin(story.source_url, src)

                    if not src.startswith('http'):
                        continue

                    # Generate filename
                    ext = 'jpg'
                    if '.' in src.split('/')[-1]:
                        ext_cand = src.split('/')[-1].split('.')[-1].split('?')[0]
                        if len(ext_cand) <= 4 and ext_cand.isalnum():
                            ext = ext_cand

                    filename = f"img_{story.id}_{hashlib.md5(src.encode()).hexdigest()[:10]}.{ext}"
                    local_img_path = images_dir / filename

                    if not local_img_path.exists():
                        try:
                            # Simple download
                            img_resp = requests.get(src, timeout=10, headers={'User-Agent': 'Mozilla/5.0'})
                            if img_resp.status_code == 200:
                                with open(local_img_path, 'wb') as f:
                                    f.write(img_resp.content)
                                logger.debug(f"Downloaded image {filename}")
                            else:
                                logger.warning(f"Failed to download image {src}: Status {img_resp.status_code}")
                        except Exception as img_err:
                            logger.warning(f"Error downloading image {src}: {img_err}")

                    if local_img_path.exists():
                        # Update src to relative path
                        try:
                            rel_path = os.path.relpath(local_img_path, chapter_path.parent)
                            # Store original src for reference/debugging/safety
                            img['data-original-src'] = src
                            # Ensure forward slashes for HTML
                            img['src'] = rel_path.replace(os.sep, '/')
                            modified = True
                        except ValueError:
                            pass

                if modified:
                    return str(soup)
        except Exception as soup_err:
            logger.error(f"Error processing images for chapter: {soup_err}")

        return content

    def scan_story_images(self, story_id: int):
        """
        Scans all downloaded chapters of a story for missing images and downloads them.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            logger.info(f"Scanning images for story '{story.title}'...")

            chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id,
                Chapter.is_downloaded == True
            ).all()

            updated_count = 0
            for chapter in chapters:
                if not chapter.local_path or not os.path.exists(chapter.local_path):
                    continue

                try:
                    with open(chapter.local_path, 'r', encoding='utf-8') as f:
                        content = f.read()

                    new_content = self._process_chapter_images(content, story, Path(chapter.local_path))

                    if content != new_content:
                        with open(chapter.local_path, 'w', encoding='utf-8') as f:
                            f.write(new_content)
                        updated_count += 1
                except Exception as e:
                    logger.error(f"Error scanning images for chapter {chapter.title}: {e}")

            logger.info(f"Finished scanning images for '{story.title}'. Updated {updated_count} chapters.")
            return updated_count

        finally:
            session.close()

    _INVALID_TITLE_MARKERS = (
        "checking your connection",
        "one moment",
        "just a moment",
        "verify you are human",
        "attention required",
        "enable javascript",
        "cloudflare",
        "security check",
        "captcha",
        "ddos protection",
        "bot check",
        "access denied",
        "403 forbidden",
        "error 429",
        "too many requests",
    )

    def _is_suspicious_title(self, title: Optional[str]) -> bool:
        if not title or not isinstance(title, str):
            return True
        low = title.strip().lower()
        if low in ("", "unknown", "unknown title"):
            return True
        return any(marker in low for marker in self._INVALID_TITLE_MARKERS)

    def _apply_feed_metadata(self, story: Story, feed_meta: Dict) -> bool:
        """
        Repairs suspicious/captcha-corrupted story titles and backfills missing
        metadata (description, cover, author) from syndication feed channel metadata.
        Returns True if any field on the story was updated.
        """
        if not isinstance(feed_meta, dict) or not feed_meta:
            return False

        updated = False
        feed_title = feed_meta.get('title')
        if feed_title and not self._is_suspicious_title(feed_title):
            if self._is_suspicious_title(story.title):
                logger.info(
                    f"Restored corrupted title for story ID {story.id}: "
                    f"{story.title!r} -> {feed_title!r} (via RSS feed)."
                )
                story.title = feed_title
                updated = True

        feed_author = feed_meta.get('author')
        if feed_author and feed_author.strip().lower() not in ("unknown", "unknown author"):
            if not story.author or story.author.strip().lower() in ("", "unknown", "unknown author"):
                story.author = feed_author.strip()
                updated = True

        feed_desc = feed_meta.get('description')
        if feed_desc and not any(m in feed_desc.lower() for m in self._INVALID_TITLE_MARKERS):
            cur_desc = (story.description or "").strip()
            cur_desc_bad = (
                not cur_desc
                or cur_desc == "No description available."
                or any(m in cur_desc.lower() for m in self._INVALID_TITLE_MARKERS)
            )
            if cur_desc_bad:
                story.description = feed_desc
                updated = True

        feed_cover = feed_meta.get('cover_url')
        if feed_cover and not story.cover_path:
            story.cover_path = feed_cover
            updated = True

        return updated

    def _update_metadata(self, story, provider):
        """
        Helper method to update story metadata using the given provider.
        Returns the fetched metadata dict, or None if updating failed.
        Re-raises RateLimitError so callers can back off cleanly.
        Guards against overwriting existing story metadata with bot-check/error pages.
        """
        try:
            metadata = provider.get_metadata(story.source_url)
            new_title = metadata.get('title')
            if self._is_suspicious_title(new_title):
                if story.title and not self._is_suspicious_title(story.title):
                    logger.warning(
                        f"Ignoring suspicious/challenge metadata title {new_title!r} for '{story.title}'."
                    )
                    return None
            else:
                story.title = new_title

            new_author = metadata.get('author')
            if new_author and new_author not in ("Unknown", "Unknown Author"):
                story.author = new_author
            elif not story.author:
                story.author = new_author or story.author

            story.cover_path = metadata.get('cover_url', story.cover_path)
            story.description = metadata.get('description', story.description)
            story.tags = metadata.get('tags', story.tags)
            story.rating = metadata.get('rating', story.rating)
            story.language = metadata.get('language', story.language)
            story.publication_status = metadata.get('publication_status', story.publication_status)
            return metadata
        except RateLimitError:
            raise
        except Exception as meta_err:
            logger.warning(f"Failed to update metadata for {story.title}: {meta_err}")
            return None

    def fill_missing_metadata(self):
        """
        Finds stories with missing metadata (empty description) OR corrupted/captcha
        titles and attempts to repair them (preferring official RSS feeds when supported).
        """
        logger.info("Checking for stories with missing metadata or corrupted titles...")
        session = SessionLocal()
        try:
            all_stories = session.query(Story).all()
            stories = [
                s for s in all_stories
                if (not s.description or not s.description.strip()) or self._is_suspicious_title(s.title)
            ]

            if not stories:
                logger.info("No stories found with missing metadata or corrupted titles.")
                return

            logger.info(f"Found {len(stories)} stories with missing metadata or corrupted titles.")
            rate_limited_sources = set()

            for story in stories:
                provider = None
                if story.provider_name:
                    provider = self.source_manager.get_provider_by_key(story.provider_name)
                if not provider:
                    provider = self.source_manager.get_provider_for_url(story.source_url)

                if provider:
                    source_key = resolve_source_key(
                        getattr(provider, 'key', None) or story.provider_name,
                        story.source_url,
                    )
                    page_blocked = (
                        source_key in rate_limited_sources
                        or rate_limiter.is_in_error_state(source_key)
                        or rate_limiter.is_background_in_cooldown(source_key) > 0
                    )
                    supports_feed = callable(getattr(provider, 'supports_feed_updates', None)) and provider.supports_feed_updates()
                    feed_key = resolve_source_key(provider.feed_source_key) if (supports_feed and getattr(provider, 'feed_source_key', None)) else None
                    feed_only = False
                    if page_blocked:
                        if feed_key and (
                            feed_key not in rate_limited_sources
                            and not rate_limiter.is_in_error_state(feed_key)
                            and rate_limiter.is_background_in_cooldown(feed_key) <= 0
                        ):
                            feed_only = True
                        else:
                            logger.info(f"Skipping metadata backfill for '{story.title}': source '{source_key}' is rate-limited.")
                            continue

                    logger.info(f"Updating metadata for: {story.title}")
                    try:
                        repaired_via_feed = False
                        feed_fn = getattr(provider, 'get_feed_updates', None)
                        if callable(feed_fn):
                            feed_data = feed_fn(story.source_url)
                            if isinstance(feed_data, dict):
                                self._apply_feed_metadata(story, feed_data.get('metadata') or {})
                                repaired_via_feed = True

                        if not repaired_via_feed:
                            if feed_only:
                                logger.info(
                                    f"Skipping HTML metadata fallback for '{story.title}': "
                                    f"source '{source_key}' page requests are paused."
                                )
                                continue
                            self._update_metadata(story, provider)

                        # Save metadata
                        self.save_metadata(story)
                    except RateLimitError as rle:
                        blocked_bucket = resolve_source_key(rle.source_key) if getattr(rle, 'source_key', None) else source_key
                        rate_limited_sources.add(blocked_bucket)
                        logger.warning(f"Rate limit hit during metadata backfill for '{blocked_bucket}': {rle}")
                    except Exception as err:
                        logger.warning(f"Failed metadata repair for '{story.title}': {err}")

            session.commit()
        except Exception as e:
            logger.error(f"Error in fill_missing_metadata: {e}")
        finally:
            session.close()

    def repair_corrupted_titles(self) -> Dict:
        """
        Scans all stories with suspicious/captcha-corrupted titles (e.g. 'Just a moment',
        'One moment — Royal Road is checking your connection') and repairs them using
        the provider's RSS feed when available (without hitting HTML pages).
        """
        session = SessionLocal()
        checked = 0
        repaired = 0
        failed = 0
        details = []
        try:
            all_stories = session.query(Story).all()
            targets = [s for s in all_stories if self._is_suspicious_title(s.title)]
            checked = len(targets)

            for story in targets:
                old_title = story.title
                provider = None
                if story.provider_name:
                    provider = self.source_manager.get_provider_by_key(story.provider_name)
                if not provider:
                    provider = self.source_manager.get_provider_for_url(story.source_url)

                if not provider:
                    failed += 1
                    details.append({'story_id': story.id, 'old_title': old_title, 'status': 'no_provider'})
                    continue

                try:
                    feed_fn = getattr(provider, 'get_feed_updates', None)
                    used_feed = False
                    if callable(feed_fn):
                        feed_data = feed_fn(story.source_url)
                        if isinstance(feed_data, dict):
                            used_feed = True
                            self._apply_feed_metadata(story, feed_data.get('metadata') or {})

                    if not used_feed:
                        self._update_metadata(story, provider)

                    if not self._is_suspicious_title(story.title):
                        repaired += 1
                        session.commit()
                        self.save_metadata(story)
                        details.append({
                            'story_id': story.id,
                            'old_title': old_title,
                            'new_title': story.title,
                            'status': 'repaired',
                            'via': 'rss' if used_feed else 'html',
                        })
                    else:
                        failed += 1
                        details.append({
                            'story_id': story.id,
                            'old_title': old_title,
                            'status': 'unchanged',
                            'via': 'rss' if used_feed else 'html',
                        })
                except Exception as e:
                    session.rollback()
                    failed += 1
                    logger.warning(f"Failed to repair title for story ID {story.id} ({old_title!r}): {e}")
                    details.append({
                        'story_id': story.id,
                        'old_title': old_title,
                        'status': 'error',
                        'error': str(e),
                    })

            return {
                'checked': checked,
                'repaired': repaired,
                'failed': failed,
                'details': details,
            }
        finally:
            session.close()

    def _log_db_diagnostics(self):
        """
        Logs detailed diagnostics about the database file and directory permissions
        to help debug 'readonly database' errors.
        """
        try:
            db_path = str(engine.url.database)
            if db_path.startswith('sqlite:///'):
                db_path = db_path.replace('sqlite:///', '')

            # Resolve absolute path
            if not os.path.isabs(db_path):
                db_path = os.path.abspath(db_path)

            logger.error(f"--- DATABASE DIAGNOSTICS for {db_path} ---")

            # Check Process User
            try:
                uid = os.getuid()
                gid = os.getgid()
                user = pwd.getpwuid(uid).pw_name
                logger.error(f"Current Process: User={user}({uid}), Group={gid}")
            except Exception as e:
                logger.error(f"Failed to get process user info: {e}")

            # Check Database File
            if os.path.exists(db_path):
                try:
                    st = os.stat(db_path)
                    owner = pwd.getpwuid(st.st_uid).pw_name
                    perms = oct(st.st_mode)[-3:]
                    writable = os.access(db_path, os.W_OK)
                    logger.error(f"DB File: Owner={owner}({st.st_uid}), Group={st.st_gid}, Perms={perms}, Writable={writable}")
                except Exception as e:
                    logger.error(f"Failed to stat DB file: {e}")
            else:
                logger.error(f"DB File does not exist at path: {db_path}")

            # Check Database Directory
            db_dir = os.path.dirname(db_path)
            if os.path.exists(db_dir):
                try:
                    st = os.stat(db_dir)
                    owner = pwd.getpwuid(st.st_uid).pw_name
                    perms = oct(st.st_mode)[-3:]
                    writable = os.access(db_dir, os.W_OK)
                    logger.error(f"DB Dir: {db_dir} | Owner={owner}({st.st_uid}), Group={st.st_gid}, Perms={perms}, Writable={writable}")
                except Exception as e:
                    logger.error(f"Failed to stat DB directory: {e}")
            else:
                logger.error(f"DB Directory does not exist: {db_dir}")

            logger.error("-------------------------------------------")

        except Exception as e:
            logger.error(f"Failed to run DB diagnostics: {e}")

    def _try_feed_update(self, story: Story, provider: BaseSource, session: Session) -> Optional[int]:
        """
        Attempts a lightweight syndication-feed update check (e.g. Royal Road RSS)
        when supported by the provider and the story already has chapters populated
        (or has a captcha-corrupted title that needs repair).
        Restores corrupted titles / missing channel metadata and appends any newly
        published chapters as 'pending'.
        Returns the number of new chapters added, or None if the caller should use
        the standard full metadata + chapter-list path.
        """
        if getattr(story, 'alternative_source_url', None):
            return None
        if not story.chapters and not self._is_suspicious_title(story.title):
            return None

        feed_meta: Dict = {}
        feed_chapters = None

        full_feed_fn = getattr(provider, 'get_feed_updates', None)
        if callable(full_feed_fn):
            feed_data = full_feed_fn(story.source_url)
            if isinstance(feed_data, dict) and isinstance(feed_data.get('chapters'), list):
                feed_meta = feed_data.get('metadata') or {}
                feed_chapters = feed_data.get('chapters')
        if feed_chapters is None:
            feed_fn = getattr(provider, 'check_updates_via_feed', None)
            if callable(feed_fn):
                res = feed_fn(story.source_url)
                if isinstance(res, list):
                    feed_chapters = res

        if not isinstance(feed_chapters, list):
            return None

        # Automatically repair captcha-corrupted story titles & missing channel metadata
        self._apply_feed_metadata(story, feed_meta)

        def safe_normalize(u: str) -> str:
            norm = provider.normalize_chapter_url(u)
            return norm if isinstance(norm, str) and norm else u

        extract_cid = getattr(provider, 'extract_chapter_id', None)
        existing_by_url = {safe_normalize(c.source_url): c for c in story.chapters if c.source_url}
        existing_by_cid = {}
        if callable(extract_cid):
            for c in story.chapters:
                if c.source_url:
                    cid = extract_cid(c.source_url)
                    if cid:
                        existing_by_cid[cid] = c

        existing_indices = [c.index for c in story.chapters if c.index is not None]
        next_index = (max(existing_indices) + 1) if existing_indices else 1
        sorted_chaps = sorted(story.chapters, key=lambda c: c.index if c.index is not None else -1)
        last_vol = (sorted_chaps[-1].volume_number or 1) if sorted_chaps else 1

        new_chapters_count = 0
        for chap_data in feed_chapters:
            raw_url = chap_data.get('url')
            if not raw_url:
                continue
            c_url = safe_normalize(raw_url)
            cid = extract_cid(c_url) if callable(extract_cid) else None
            existing = existing_by_url.get(c_url) or (existing_by_cid.get(cid) if cid else None)
            published_date = chap_data.get('published_date')

            if existing:
                if not existing.published_date and published_date:
                    existing.published_date = published_date
            else:
                new_chap = Chapter(
                    title=chap_data.get('title') or f"Chapter {next_index}",
                    source_url=c_url,
                    story_id=story.id,
                    index=next_index,
                    volume_number=last_vol,
                    status='pending',
                    published_date=published_date,
                )
                session.add(new_chap)
                existing_by_url[c_url] = new_chap
                if cid:
                    existing_by_cid[cid] = new_chap
                next_index += 1
                new_chapters_count += 1

        story.last_checked = func.now()
        if new_chapters_count > 0:
            story.last_updated = func.now()
            logger.info(f"RSS feed check found {new_chapters_count} new chapter(s) for '{story.title}'.")
            self.notification_manager.dispatch('on_new_chapters', {
                'story_title': story.title,
                'new_chapters_count': new_chapters_count,
                'story_id': story.id,
            })
        else:
            logger.info(f"RSS feed check found no new chapters for '{story.title}'.")

        session.commit()
        self.save_metadata(story)
        return new_chapters_count

    def check_story_updates(self, story_id: int, force: bool = False, feed_only: bool = False):
        """
        Fetches metadata and chapter list for a single story and updates the database.
        Uses lightweight syndication-feed checks (e.g. Royal Road RSS) when available
        for stories with existing chapters, avoiding full HTML page scrapes on routine polls.
        When `feed_only=True`, only the syndication feed is attempted (used when full page
        scraping is paused/rate-limited so RSS update detection continues safely).
        When `force=False` (automated polling), skips fetching the chapter list if
        the provider reports an unchanged `chapter_count` and existing chapters are
        already populated (saving ~50% of polling requests on sources like AO3).
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            logger.info(f"Checking updates for story: {story.title}")

            provider = None
            if story.provider_name:
                provider = self.source_manager.get_provider_by_key(story.provider_name)

            if not provider:
                provider = self.source_manager.get_provider_for_url(story.source_url)

            if not provider:
                raise ValueError(f"No provider found for story: {story.title}")

            # Backfill provider_name if it was previously unset
            p_key = getattr(provider, 'key', None)
            if not story.provider_name and isinstance(p_key, str) and p_key:
                story.provider_name = p_key

            # Lightweight RSS/syndication update check (e.g. Royal Road /fiction/syndication/<id>)
            feed_new_count = self._try_feed_update(story, provider, session)
            if feed_new_count is not None:
                return feed_new_count

            if feed_only:
                logger.info(
                    f"Skipping HTML fallback for '{story.title}': running in feed-only mode "
                    f"while '{story.provider_name or 'source'}' page requests are paused."
                )
                return 0

            # Fetch metadata and update story
            metadata = self._update_metadata(story, provider)

            # Fast path for automated polling: skip chapter-list request if remote chapter_count
            # is unchanged and we already have chapter dates (or it's a single-chapter work).
            remote_count = metadata.get('chapter_count') if isinstance(metadata, dict) else None
            existing_count = len(story.chapters)
            has_alt_source = bool(getattr(story, 'alternative_source_url', None))
            has_dates_or_oneshot = (
                existing_count == 1
                or any(c.published_date is not None for c in story.chapters)
            )
            if (
                not force
                and isinstance(remote_count, int)
                and remote_count > 0
                and existing_count == remote_count
                and has_dates_or_oneshot
                and not has_alt_source
            ):
                logger.info(
                    f"Skipping chapter list fetch for '{story.title}': "
                    f"remote chapter count ({remote_count}) unchanged."
                )
                story.last_checked = func.now()
                session.commit()
                self.save_metadata(story)
                return 0

            # Determine last chapter for optimization
            last_chapter = self._get_last_chapter_info(story)

            # Fetch current chapters from source
            remote_chapters = provider.get_chapter_list(
                story.source_url,
                last_chapter=last_chapter,
                metadata=metadata,
            )

            # Fetch and merge alternative source chapters if configured
            if getattr(story, 'alternative_source_url', None):
                alt_provider = self.source_manager.get_provider_for_url(story.alternative_source_url)
                if alt_provider:
                    try:
                        logger.info(f"Checking alternative source for updates: {story.alternative_source_url}")
                        alt_chapters = alt_provider.get_chapter_list(story.alternative_source_url)
                        
                        # Match/merge to avoid duplicates based on normalized titles and published dates
                        import re
                        def norm_title(t):
                            return re.sub(r'[^a-zA-Z0-9]', '', t or '').lower()
                        
                        primary_normalized = {norm_title(c.get('title')) for c in remote_chapters if c.get('title')}
                        primary_dates = {c.get('published_date') for c in remote_chapters if c.get('published_date')}

                        for alt_c in alt_chapters:
                            alt_title = alt_c.get('title')
                            alt_norm = norm_title(alt_title)
                            alt_date = alt_c.get('published_date')

                            is_duplicate = False
                            if alt_norm and alt_norm in primary_normalized:
                                is_duplicate = True
                            elif alt_date and alt_date in primary_dates:
                                is_duplicate = True

                            if not is_duplicate:
                                remote_chapters.append(alt_c)
                                if alt_norm:
                                    primary_normalized.add(alt_norm)
                                if alt_date:
                                    primary_dates.add(alt_date)
                        
                        # Sort all remote chapters by published_date ASC (oldest first)
                        remote_chapters.sort(key=lambda x: x.get('published_date') or datetime.min)
                    except Exception as e:
                        logger.error(f"Error fetching alternative updates for story {story_id}: {e}")

            # Get existing chapters from DB
            existing_chapter_urls = {c.source_url for c in story.chapters}

            new_chapters_count = 0
            for i, chap_data in enumerate(remote_chapters):
                published_date = chap_data.get('published_date')
                volume_title = chap_data.get('volume_title')
                volume_number = chap_data.get('volume_number', 1)
                idx = chap_data.get('index', i + 1)

                tags_list = chap_data.get('tags', [])
                tags_str = ','.join(tags_list) if tags_list else None

                if chap_data['url'] not in existing_chapter_urls:
                    has_access = chap_data.get('has_access', True)
                    new_chapter = Chapter(
                        title=chap_data['title'],
                        source_url=chap_data['url'],
                        story_id=story.id,
                        index=idx,
                        status='pending' if has_access else 'locked',
                        published_date=published_date,
                        volume_title=volume_title,
                        volume_number=volume_number,
                        tags=tags_str
                    )
                    session.add(new_chapter)
                    if has_access:
                        new_chapters_count += 1
                else:
                    # Update existing
                     for ec in story.chapters:
                         if ec.source_url == chap_data['url']:
                             if not ec.published_date and published_date:
                                 ec.published_date = published_date
                             if ec.index != idx:
                                 ec.index = idx
                             if volume_title and ec.volume_title != volume_title:
                                 ec.volume_title = volume_title
                             if volume_number and ec.volume_number != volume_number:
                                 ec.volume_number = volume_number
                             if tags_str and ec.tags != tags_str:
                                 ec.tags = tags_str
                             
                             # Transition from locked to pending if access granted now
                             has_access = chap_data.get('has_access', True)
                             if ec.status == 'locked' and has_access:
                                 ec.status = 'pending'
                                 new_chapters_count += 1
                             break

            story.last_checked = func.now()
            if new_chapters_count > 0:
                story.last_updated = func.now()
                logger.info(f"Found {new_chapters_count} new chapters for '{story.title}'")

                # Notify
                self.notification_manager.dispatch('on_new_chapters', {
                    'story_title': story.title,
                    'new_chapters_count': new_chapters_count,
                    'story_id': story.id
                })
            else:
                logger.info(f"No new chapters for '{story.title}'")

            session.commit()

            # Save metadata
            self.save_metadata(story)

            return new_chapters_count

        except Exception as e:
            logger.error(f"Error checking updates for story {story_id}: {e}")
            if "readonly database" in str(e) or "OperationalError" in str(e):
                self._log_db_diagnostics()
            session.rollback()
            raise e
        finally:
            session.close()

    def retry_failed_chapters(self, story_id: int):
        """
        Resets 'failed' chapters to 'pending' for the given story.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            failed_chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id,
                Chapter.status == 'failed'
            ).all()

            count = 0
            for chapter in failed_chapters:
                chapter.status = 'pending'
                count += 1

            session.commit()
            logger.info(f"Queued {count} failed chapters for retry for story '{story.title}'")
            return count
        except Exception as e:
            logger.error(f"Error retrying chapters for story {story_id}: {e}")
            session.rollback()
            raise e
        finally:
            session.close()
    def get_story_schedule(self, story_id: int):
        """
        Analyzes the release schedule for a story and predicts next chapter.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                return None

            chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id,
                Chapter.published_date != None
            ).order_by(Chapter.published_date).all()

            if len(chapters) < 2:
                return {
                    'story_title': story.title,
                    'prediction': None,
                    'history': []
                }

            # Calculate intervals
            dates = [c.published_date for c in chapters]
            intervals = []
            for i in range(1, len(dates)):
                delta = dates[i] - dates[i-1]
                intervals.append(delta.total_seconds())

            avg_interval_seconds = sum(intervals) / len(intervals)

            last_date = dates[-1]
            next_date = last_date + timedelta(seconds=avg_interval_seconds)

            return {
                'story_title': story.title,
                'prediction': next_date,
                'avg_interval_days': avg_interval_seconds / 86400,
                'history_count': len(chapters)
            }
        finally:
            session.close()

    def delete_story(self, story_id: int, delete_content: bool):
        """
        Deletes a story and optionally its downloaded content.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            if delete_content:
                logger.info(f"Deleting content for story '{story.title}'...")

                # Delete new structure
                story_path = self.library_manager.get_story_path(story)
                if story_path.exists():
                    try:
                        shutil.rmtree(story_path)
                        logger.info(f"Deleted story directory: {story_path}")
                    except Exception as e:
                        logger.error(f"Failed to delete directory {story_path}: {e}")

                # Cleanup Legacy Paths (Best Effort)
                download_path = config_manager.get('download_path', 'verification_downloads')
                try:
                    candidates = glob.glob(os.path.join(download_path, f"{story_id}_*"))
                    for cand in candidates:
                        if os.path.isdir(cand):
                            shutil.rmtree(cand)
                            logger.info(f"Deleted legacy directory: {cand}")
                except Exception as e:
                     logger.error(f"Error during fallback deletion: {e}")

            # Delete database records
            # Diagnostics: Find all tables referencing 'chapters' in the active database
            try:
                cursor = session.connection().connection.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = [row[0] for row in cursor.fetchall()]
                referencing_fks = []
                for tbl in tables:
                    cursor.execute(f"PRAGMA foreign_key_list({tbl})")
                    for fk in cursor.fetchall():
                        if fk[2] == 'chapters':
                            referencing_fks.append((tbl, fk[3], fk[4]))
                logger.info(f"[Delete Story {story_id}] Tables referencing 'chapters' table: {referencing_fks}")
                
                # Fetch chapter IDs
                cursor.execute("SELECT id FROM chapters WHERE story_id = ?", (story_id,))
                chap_ids = [row[0] for row in cursor.fetchall()]
                logger.info(f"[Delete Story {story_id}] Chapter IDs to delete: {chap_ids}")
                
                if chap_ids:
                    placeholders = ','.join('?' for _ in chap_ids)
                    cursor.execute(f"SELECT id, chapter_id, story_id FROM download_history WHERE chapter_id IN ({placeholders})", chap_ids)
                    logger.info(f"[Delete Story {story_id}] Pre-delete matching download_history rows: {cursor.fetchall()}")
                else:
                    logger.info(f"[Delete Story {story_id}] No chapters found in DB.")
            except Exception as diag_e:
                logger.warning(f"Failed to run pre-deletion diagnostics: {diag_e}")

            # 1. Delete all download_history records referencing the story or its chapters
            db_conn = session.connection().connection
            cursor = db_conn.cursor()
            
            cursor.execute(
                "DELETE FROM download_history WHERE story_id = ? OR chapter_id IN (SELECT id FROM chapters WHERE story_id = ?)",
                (story_id, story_id)
            )
            logger.info(f"[Delete Story {story_id}] Deleted {cursor.rowcount} rows from download_history in transaction.")

            # Mid-delete verification: Query history table inside the transaction before deleting chapters
            if 'chap_ids' in locals() and chap_ids:
                placeholders = ','.join('?' for _ in chap_ids)
                cursor.execute(f"SELECT id, chapter_id, story_id FROM download_history WHERE chapter_id IN ({placeholders})", chap_ids)
                logger.info(f"[Delete Story {story_id}] Mid-delete matching download_history rows: {cursor.fetchall()}")

            # 2. Delete all chapters belonging to the story
            cursor.execute(
                "DELETE FROM chapters WHERE story_id = ?",
                (story_id,)
            )

            # 3. Delete the story itself
            cursor.execute(
                "DELETE FROM stories WHERE id = ?",
                (story_id,)
            )

            db_conn.commit()
            session.commit()
            logger.info(f"Story {story_id} deleted successfully.")

        except Exception as e:
            session.rollback()
            try:
                # Use a completely fresh, direct sqlite3 connection to avoid the rolled back session transaction
                import sqlite3
                # Get the database path
                db_url = str(engine.url)
                db_path = db_url.replace("sqlite:///", "")
                if os.path.exists(db_path):
                    conn = sqlite3.connect(db_path)
                    cursor = conn.cursor()
                    
                    # Capture chapter IDs we tried to delete
                    chap_ids = chap_ids if 'chap_ids' in locals() else []
                    if chap_ids:
                        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                        tables = [row[0] for row in cursor.fetchall()]
                        referencing_cols = []
                        for tbl in tables:
                            cursor.execute(f"PRAGMA foreign_key_list({tbl})")
                            for fk in cursor.fetchall():
                                if fk[2] == 'chapters':
                                    referencing_cols.append((tbl, fk[3]))
                        
                        logger.error(f"[Delete Story {story_id}] Direct SQLite Tables referencing 'chapters': {referencing_cols}")
                        for tbl, col in referencing_cols:
                            placeholders = ','.join('?' for _ in chap_ids)
                            cursor.execute(f"SELECT * FROM {tbl} WHERE {col} IN ({placeholders})", chap_ids)
                            rows = cursor.fetchall()
                            if rows:
                                # Get column names and types
                                cursor.execute(f"PRAGMA table_info({tbl})")
                                cols_info = cursor.fetchall()
                                logger.error(f"[Delete Story {story_id}] Table {tbl} schema: {cols_info}")
                                logger.error(f"[Delete Story {story_id}] Found referencing rows in SQLite {tbl}.{col}:")
                                for r in rows:
                                    logger.error(f"  Row: {r} (Types: {[type(val).__name__ for val in r]})")
                            else:
                                logger.error(f"[Delete Story {story_id}] No referencing rows found in SQLite {tbl}.{col} for IDs {chap_ids[:5]}...")
                    else:
                        logger.error(f"[Delete Story {story_id}] No chapter IDs captured for SQLite diagnostics.")
                    conn.close()
            except Exception as diag_e:
                logger.error(f"Failed to execute direct SQLite diagnostics: {diag_e}", exc_info=True)
            
            logger.error(f"Error deleting story {story_id}: {e}")
            raise e
        finally:
            session.close()

    def verify_story_content(self, story_id: int):
        """
        Verifies and re-downloads content for all downloaded chapters of a story.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            logger.info(f"Starting content verification for story '{story.title}'...")

            chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id,
                Chapter.status == 'downloaded'
            ).all()

            if not chapters:
                logger.info("No downloaded chapters to verify.")
                return

            provider = self.source_manager.get_provider_for_url(story.source_url)
            if not provider:
                 raise ValueError(f"Provider not found for story URL: {story.source_url}")

            stats = {
                'verified': 0,
                'updated': 0,
                'failed': 0,
                'deferred': 0,
                'total': len(chapters)
            }

            source_key = resolve_source_key(
                getattr(provider, 'key', None) or story.provider_name,
                story.source_url,
            )

            with rate_limiter.download_context():
                for idx, chapter in enumerate(chapters):
                    if rate_limiter.is_in_error_state(source_key) or rate_limiter.is_background_in_cooldown(source_key) > 0:
                        remaining = len(chapters) - idx
                        stats['deferred'] += remaining
                        logger.warning(
                            f"Stopping content verification for '{story.title}': "
                            f"source '{source_key}' is rate-limited ({remaining} chapters deferred)."
                        )
                        break

                    try:
                        # 1. Fetch remote content
                        remote_content = provider.get_chapter_content(chapter.source_url)

                        # 2. Determine local path
                        filepath = Path(chapter.local_path) if chapter.local_path else self.library_manager.get_chapter_absolute_path(story, chapter)

                        # Ensure directory exists if path was reconstructed
                        self.library_manager.ensure_directories(filepath.parent)

                        # 3. Process images (updates content string)
                        remote_content = self._process_chapter_images(remote_content, story, filepath)

                        # 4. Compare with local content
                        local_content = ""
                        if filepath.exists():
                            with open(filepath, 'r', encoding='utf-8') as f:
                                local_content = f.read()

                        # Normalize for comparison: strip whitespace
                        # Note: _process_chapter_images uses BeautifulSoup which might normalize HTML structure.
                        # If comparison fails frequently due to minor formatting, we might need a better diff.
                        if remote_content.strip() != local_content.strip():
                            logger.info(f"Content mismatch for chapter {chapter.title}. Updating...")
                            with open(filepath, 'w', encoding='utf-8') as f:
                                f.write(remote_content)
                            stats['updated'] += 1

                            # Update path if it was missing
                            if not chapter.local_path:
                                chapter.local_path = str(filepath)
                                session.commit()
                        else:
                            stats['verified'] += 1

                    except RateLimitError as rle:
                        remaining = len(chapters) - idx
                        stats['deferred'] += remaining
                        logger.warning(
                            f"Rate limit hit verifying '{story.title}' ({rle}). "
                            f"Deferred remaining {remaining} chapters instead of failing."
                        )
                        break

                    except Exception as e:
                        logger.error(f"Failed to verify chapter {chapter.title}: {e}")
                        stats['failed'] += 1

            logger.info(f"Verification complete for '{story.title}'. Stats: {stats}")

            # Notify
            deferred_note = f", Deferred (rate-limited): {stats['deferred']}" if stats['deferred'] else ""
            self.notification_manager.dispatch('on_verification_complete', {
                'story_title': story.title,
                'story_id': story.id,
                'stats': stats,
                'message': (
                    f"Verification complete. Verified: {stats['verified']}, "
                    f"Updated: {stats['updated']}, Failed: {stats['failed']}{deferred_note}"
                )
            })

            return stats

        except Exception as e:
            logger.error(f"Error verifying story {story_id}: {e}")
            raise e
        finally:
            session.close()

    def get_calendar_events(self, start=None, end=None):
        """
        Returns calendar events for all stories.
        """
        session = SessionLocal()
        try:
            stories = session.query(Story).filter(Story.is_monitored == True).all()
            events = []

            for story in stories:
                # Get history
                chapters = session.query(Chapter).filter(
                    Chapter.story_id == story.id,
                    Chapter.published_date != None
                ).all()

                valid_dates = []

                for chap in chapters:
                    pub_date = chap.published_date
                    if not pub_date:
                        continue

                    # Normalize all to naive UTC to prevent mixed naive/aware comparison crashes
                    if pub_date.tzinfo is not None:
                        # Convert to UTC and remove tzinfo
                        pub_date = pub_date.astimezone(timezone.utc).replace(tzinfo=None)

                    valid_dates.append(pub_date)

                    events.append({
                        'title': f"{story.title} - {chap.title}",
                        'start': pub_date.isoformat() + "Z", # Append Z manually since we stripped tzinfo but know it's UTC
                        'color': '#3788d8', # Blue for past
                        'url': f"/story/{story.id}"
                    })

                # Prediction (we call internal method but need new session or pass session)
                # To avoid session conflict, we can reimplement logic or use the same session if refactored.
                # Here we just re-query chapters which is fine but slightly inefficient.
                # Actually, calling self.get_story_schedule creates a NEW session. This is fine as long as we are not in a transaction that blocks.
                # But since we are inside a session here, it might be better to close this one or make get_story_schedule accept a session.

                # Let's reimplement lightweight prediction here or rely on the other method.
                # Since we are using SQLite with check_same_thread=False, it should be OK.

                sorted_dates = sorted(valid_dates)
                if len(sorted_dates) >= 2:
                     intervals = []
                     for i in range(1, len(sorted_dates)):
                         delta = sorted_dates[i] - sorted_dates[i-1]
                         intervals.append(delta.total_seconds())

                     avg = sum(intervals) / len(intervals)

                     # Predict next 5 chapters
                     last_date = sorted_dates[-1]

                     # All dates in sorted_dates are now naive (normalized to UTC)
                     # So we use naive UTC now
                     now = datetime.now(timezone.utc).replace(tzinfo=None)

                     # Start from the last known date
                     next_prediction = last_date + timedelta(seconds=avg)

                     # Find the next valid slot in the FUTURE
                     # We keep adding the interval to the original cadence until we land in the future.
                     # This preserves the rhythm (e.g. every 2 days) rather than resetting the clock to 'now'.
                     while next_prediction < now:
                         next_prediction += timedelta(seconds=avg)

                     for i in range(5):
                        events.append({
                            'title': f"{story.title} - Predicted",
                            'start': next_prediction.isoformat() + "Z",
                            'color': '#28a745', # Green
                            'url': f"/story/{story.id}",
                            'allDay': True
                        })
                        next_prediction += timedelta(seconds=avg)

            return events
        finally:
            session.close()
