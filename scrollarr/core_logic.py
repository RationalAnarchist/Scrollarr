import re
from abc import ABC, abstractmethod
from typing import List, Dict, Optional
from bs4 import BeautifulSoup

# The "Contract" for any new website (Royal Road, AO3, etc.)
class BaseSource(ABC):
    key: str = ""
    name: str = ""
    is_enabled_by_default: bool = True
    # Optional separate rate-limit bucket for lightweight feed (RSS/Atom) requests, so that
    # blocks on full page scraping don't stop new-chapter detection via the feed.
    feed_source_key: Optional[str] = None

    @abstractmethod
    def identify(self, url: str) -> bool:
        """Returns True if this provider handles the given URL."""
        pass

    @abstractmethod
    def get_metadata(self, url: str) -> Dict:
        """Returns title, author, description, and cover_url."""
        pass

    @abstractmethod
    def get_chapter_list(self, url: str, **kwargs) -> List[Dict]:
        """Returns a list of chapter objects: {id, title, url}."""
        pass

    @abstractmethod
    def get_chapter_content(self, chapter_url: str) -> str:
        """Returns the raw HTML/Text content of a single chapter."""
        pass

    @abstractmethod
    def search(self, query: str) -> List[Dict]:
        """
        Searches for stories matching the query.
        Returns a list of dictionaries containing metadata (title, url, author, etc.).
        """
        pass

    def normalize_chapter_url(self, url: str) -> str:
        """
        Normalizes chapter URLs for deduplication.
        Defaults to returning the original URL.
        """
        return url

    def normalize_story_url(self, url: str) -> str:
        """
        Normalizes story URLs to their canonical form before storing or caching.
        Defaults to returning the original URL.
        """
        return url

    def get_batch_chapter_contents(self, story_url: str, chapters: List[Dict]) -> Optional[Dict[str, str]]:
        """
        Optional optimization: fetches multiple chapters in a single network request
        and returns a mapping of {chapter_source_url: html_content}.
        Returns None if the provider does not support batch chapter fetching.
        """
        return None

    def parse_clipped_page(self, url: str, html_content: str) -> Optional[Dict]:
        """
        Optional hook for parsing a user-clipped page HTML sent directly from a browser.
        Returns a structured dict describing either a 'chapter' or 'story' page,
        or None to fall back to generic HTML extraction.
        """
        return None

    def check_updates_via_feed(self, url: str) -> Optional[List[Dict]]:
        """
        Optional lightweight update check using an official syndication feed (e.g. RSS/Atom).
        Returns a list of recent chapter dicts ({'title', 'url', 'published_date'}) in
        chronological order (oldest first), or None if feed-based update checking is
        not supported or disabled for this provider.
        """
        return None

    def supports_feed_updates(self) -> bool:
        """
        Returns True if this provider can detect new chapters via a syndication feed
        (and feed checking is currently enabled). Used to keep update detection running
        while full page scraping is rate-limited or blocked.
        """
        return False

    def get_feed_updates(self, url: str) -> Optional[Dict]:
        """
        Optional lightweight feed fetch returning both channel-level story metadata
        and recent chapters: {'metadata': {...}, 'chapters': [...]}.
        Defaults to wrapping check_updates_via_feed() if implemented.
        """
        chapters = self.check_updates_via_feed(url)
        if isinstance(chapters, list):
            return {'metadata': {}, 'chapters': chapters}
        return None

    def remove_hidden_elements(self, soup: BeautifulSoup, root_element):
        """
        Removes elements that are hidden via CSS classes (display: none) or inline styles.
        Args:
            soup: The BeautifulSoup object of the entire page (to access <style> blocks).
            root_element: The element (or soup) from which to remove hidden content.
        """
        if not root_element:
            return

        hidden_classes = set()
        # Scan all style tags in the soup (document)
        for style in soup.find_all('style'):
            if style.string:
                # Look for class definitions with display: none
                matches = re.finditer(r'\.([a-zA-Z0-9_\-]+)\s*\{[^}]*display\s*:\s*none', style.string, re.IGNORECASE | re.DOTALL)
                for match in matches:
                    hidden_classes.add(match.group(1))

        # Check for inline styles display:none
        # Note: root_element might be a tag or the soup itself
        if hasattr(root_element, 'find_all'):
            for tag in root_element.find_all(style=re.compile(r'display\s*:\s*none', re.IGNORECASE)):
                tag.decompose()

            # Remove elements with hidden classes
            if hidden_classes:
                for hidden_class in hidden_classes:
                    for tag in root_element.find_all(class_=hidden_class):
                        tag.decompose()

    def set_config(self, config: Dict):
        """
        Sets provider-specific configuration (e.g. cookies, API keys).
        """
        pass

# The "Dispatcher" that picks the right source
class SourceManager:
    def __init__(self):
        self.providers: List[BaseSource] = []

    def register_provider(self, provider: BaseSource):
        self.providers.append(provider)

    def clear_providers(self):
        self.providers = []

    def get_provider_for_url(self, url: str) -> Optional[BaseSource]:
        for provider in self.providers:
            if provider.identify(url):
                return provider
        return None

    def get_provider_by_key(self, key: str) -> Optional[BaseSource]:
        for provider in self.providers:
            if provider.key == key:
                return provider
        return None
