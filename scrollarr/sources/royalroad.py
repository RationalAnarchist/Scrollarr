from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from typing import List, Dict, Optional
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
import json
import re
from datetime import datetime, timezone

from ..core_logic import BaseSource
from ..polite_requester import PoliteRequester, CHALLENGE_MARKERS
from ..config import config_manager

_TITLE_RE = re.compile(r'<title[^>]*>(.*?)</title>', re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r'<h1[^>]*>(.*?)</h1>', re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r'<[^>]+>')


def _looks_like_challenge_html(text: str) -> bool:
    """Cheap check of <title>/<h1> for interstitial markers, without a full HTML parse."""
    if not isinstance(text, str) or not text:
        return False
    head = text[:60000]
    stripped = head.lstrip('\ufeff\r\n\t ').lower()
    # RSS/XML feeds and pages carrying real Royal Road content are never interstitials,
    # even if a story or chapter happens to be titled e.g. "Just a Moment".
    if stripped.startswith(('<?xml', '<rss')):
        return False
    if any(sig in text for sig in ('chapter-inner', 'id="chapters"', 'fiction-list-item')):
        return False
    parts = []
    for pattern in (_TITLE_RE, _H1_RE):
        m = pattern.search(head)
        if m:
            parts.append(_TAG_RE.sub(' ', m.group(1)))
    combined = ' '.join(parts).lower()
    return any(marker in combined for marker in CHALLENGE_MARKERS)


def royalroad_challenge_detector(response) -> bool:
    """Detects Royal Road / Cloudflare interstitials served with HTTP 200."""
    return _looks_like_challenge_html(getattr(response, 'text', None))


class RoyalRoadSource(BaseSource):
    BASE_URL = "https://www.royalroad.com"
    key = "royalroad"
    name = "Royal Road"
    feed_source_key = "royalroad-feed"

    def __init__(self):
        self.requester = PoliteRequester(
            source_key=self.key,
            user_agent=(config_manager.get('royalroad_user_agent', '') or None),
            challenge_detector=royalroad_challenge_detector,
        )
        self.use_rss_updates: Optional[bool] = None

    def set_config(self, config: Dict):
        if isinstance(config, dict) and 'use_rss_updates' in config:
            val = config.get('use_rss_updates')
            if isinstance(val, str):
                self.use_rss_updates = val.strip().lower() in ('true', '1', 'yes')
            else:
                self.use_rss_updates = bool(val)

    def _rss_enabled(self) -> bool:
        if self.use_rss_updates is not None:
            return self.use_rss_updates
        return bool(config_manager.get('royalroad_use_rss_updates', True))

    def supports_feed_updates(self) -> bool:
        return self._rss_enabled()

    def get_rss_url(self, url: str) -> Optional[str]:
        fiction_id = self.extract_fiction_id(url)
        if not fiction_id:
            return None
        return f"{self.BASE_URL}/fiction/syndication/{fiction_id}"

    def identify(self, url: str) -> bool:
        return 'royalroad.com' in url

    @staticmethod
    def extract_fiction_id(url: str) -> Optional[str]:
        if not url:
            return None
        match = re.search(r'royalroad\.com/fiction/(\d+)', url, re.IGNORECASE)
        return match.group(1) if match else None

    @staticmethod
    def extract_chapter_id(url: str) -> Optional[str]:
        if not url:
            return None
        match = re.search(
            r'royalroad\.com/fiction/(?:\d+(?:/[^/?#]+)?/)?chapter/(\d+)',
            url,
            re.IGNORECASE,
        )
        return match.group(1) if match else None

    def normalize_story_url(self, url: str) -> str:
        if not url or 'royalroad.com' not in url.lower():
            return url
        parsed = urlparse(url)
        # Strip /chapter/... suffix if a chapter URL was passed
        path = re.sub(r'/chapter/\d+.*$', '', parsed.path, flags=re.IGNORECASE).rstrip('/')
        if re.match(r'^/fiction/\d+', path, re.IGNORECASE):
            return f"{self.BASE_URL}{path}"
        return url

    def normalize_chapter_url(self, url: str) -> str:
        if not url or 'royalroad.com' not in url.lower():
            return url
        parsed = urlparse(url)
        path = parsed.path.rstrip('/')
        if re.match(r'^/fiction/(?:\d+(?:/[^/]+)?/)?chapter/\d+', path, re.IGNORECASE):
            return f"{self.BASE_URL}{path}"
        return url

    _CHALLENGE_MARKERS = CHALLENGE_MARKERS

    def _raise_if_challenge_page(self, soup: BeautifulSoup, url: str):
        """Detects anti-bot / connection-check interstitial pages so we never corrupt story metadata."""
        # Pages with real Royal Road content are never interstitials, even if titled "Just a Moment".
        if soup.select_one('.chapter-inner, table#chapters, .fiction-list-item'):
            return
        title_text = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
        h1_text = (soup.find('h1').get_text(" ", strip=True) if soup.find('h1') else "").lower()
        combined = f"{title_text} {h1_text}"
        if any(marker in combined for marker in self._CHALLENGE_MARKERS):
            raise RuntimeError(
                f"Royal Road returned a bot-check interstitial page for {url}; "
                f"skipping to preserve existing story metadata."
            )

    def _parse_metadata_soup(self, soup: BeautifulSoup) -> Dict:
        title_tag = soup.find('h1')
        title = title_tag.get_text(strip=True) if title_tag else "Unknown Title"

        author_tag = soup.find('h4')
        author = "Unknown Author"
        if author_tag:
            author_link = author_tag.find('a')
            if author_link:
                author = author_link.get_text(strip=True)
            else:
                text = author_tag.get_text(strip=True)
                if text.lower().startswith('by '):
                    author = text[3:].strip()
                else:
                    author = text

        description_div = soup.select_one('.description > .hidden-content')
        if not description_div:
            description_div = soup.select_one('.description')

        description = description_div.get_text("\n", strip=True) if description_div else "No description available."

        cover_img = soup.select_one('img.thumbnail')
        cover_url = None
        if cover_img and cover_img.has_attr('src'):
            cover_url = urljoin(self.BASE_URL, cover_img['src'])

        # New metadata fields
        tags = []
        for tag in soup.select('.tags .fiction-tag'):
            tags.append(tag.get_text(strip=True))

        rating = None
        # Try JSON-LD first
        ld_json = soup.find('script', type='application/ld+json')
        if ld_json and ld_json.string:
            try:
                data = json.loads(ld_json.string)
                if 'aggregateRating' in data:
                    rating = str(round(float(data['aggregateRating'].get('ratingValue', 0)), 2))
                if not tags and 'genre' in data:
                    # JSON-LD genre is a list of strings
                    tags = data['genre']
            except Exception:
                pass

        status = "Unknown"
        # Look for status label in labels
        status_labels = soup.select('.label')
        for label in status_labels:
            text = label.get_text(strip=True).upper()
            if text in ['COMPLETED', 'ONGOING', 'HIATUS', 'DROPPED', 'STUB']:
                status = text.title()
                break

        language = "English"

        chapter_count = len(soup.select('table#chapters tr.chapter-row'))

        result = {
            'title': title,
            'author': author,
            'description': description,
            'cover_url': cover_url,
            'tags': ", ".join(tags) if tags else None,
            'rating': rating,
            'language': language,
            'publication_status': status
        }
        if chapter_count > 0:
            result['chapter_count'] = chapter_count
        return result

    def get_metadata(self, url: str) -> Dict:
        response = self.requester.get(url)
        soup = BeautifulSoup(response.text, 'html.parser')
        self._raise_if_challenge_page(soup, url)
        return self._parse_metadata_soup(soup)

    def _parse_chapter_list_soup(self, soup: BeautifulSoup) -> List[Dict]:
        chapters = []
        table = soup.find('table', id='chapters')
        if table:
            for row in table.find_all('tr', class_='chapter-row'):
                link = row.find('a', href=True)

                published_date = None
                time_tag = row.find('time')
                if time_tag and time_tag.has_attr('datetime'):
                    try:
                        dt_str = time_tag['datetime']
                        # Robust parsing for cross-version compatibility (e.g. Python < 3.11)
                        # Extract the base ISO 8601 string: YYYY-MM-DDTHH:MM:SS
                        base_dt_str = dt_str[:19]
                        published_date = datetime.strptime(base_dt_str, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                    except Exception as e:
                        print(f"Failed to parse RoyalRoad date: {e}")

                if link:
                    title = link.get_text(strip=True)
                    chapter_url = urljoin(self.BASE_URL, link['href'])
                    chapters.append({
                        'title': title,
                        'url': chapter_url,
                        'published_date': published_date
                    })
        return chapters

    def get_chapter_list(self, url: str, **kwargs) -> List[Dict]:
        response = self.requester.get(url)
        soup = BeautifulSoup(response.text, 'html.parser')
        self._raise_if_challenge_page(soup, url)
        return self._parse_chapter_list_soup(soup)

    def _parse_rss_feed_full(self, xml_text: str, url: str = "") -> Dict:
        """
        Parses a Royal Road RSS syndication feed into both channel-level story metadata
        (title, description, cover_url, author) and chronological chapter dicts.
        """
        if not xml_text or not xml_text.strip():
            return {'metadata': {}, 'chapters': []}

        # Strip UTF-8 BOM (both unicode \ufeff and Latin-1 misdecoded \xef\xbb\xbf) and illegal XML 1.0 control chars
        stripped = xml_text.lstrip('\ufeff\r\n\t ')
        if stripped.startswith('\xef\xbb\xbf'):
            stripped = stripped[3:].lstrip('\ufeff\r\n\t ')
        stripped = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', stripped)

        # Guard against HTML anti-bot interstitial pages returned instead of XML
        if stripped.lower().startswith(('<!doctype html', '<html')):
            soup = BeautifulSoup(stripped, 'html.parser')
            self._raise_if_challenge_page(soup, url)
            raise RuntimeError(f"Royal Road RSS feed returned HTML instead of XML for {url}")

        try:
            root = ET.fromstring(stripped)
        except ET.ParseError as first_err:
            # Retry after escaping any unescaped bare ampersands in RSS descriptions/titles
            escaped = re.sub(r'&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)', '&amp;', stripped)
            try:
                root = ET.fromstring(escaped)
            except ET.ParseError:
                soup = BeautifulSoup(stripped, 'html.parser')
                self._raise_if_challenge_page(soup, url)
                raise RuntimeError(f"Failed to parse Royal Road RSS XML for {url}: {first_err}")

        metadata: Dict[str, Optional[str]] = {}
        channel = root.find('channel')
        if channel is not None:
            ch_title_el = channel.find('title')
            if ch_title_el is not None and ch_title_el.text and ch_title_el.text.strip():
                clean_title = re.sub(
                    r'\s*[\|\-]\s*Royal\s*Road\s*$',
                    '',
                    ch_title_el.text.strip(),
                    flags=re.IGNORECASE,
                ).strip()
                if clean_title:
                    metadata['title'] = clean_title

            ch_desc_el = channel.find('description')
            if ch_desc_el is not None and ch_desc_el.text and ch_desc_el.text.strip():
                desc_text = BeautifulSoup(ch_desc_el.text.strip(), 'html.parser').get_text("\n", strip=True)
                # Ignore Royal Road's generic feed boilerplate: "Latest updates of (Story Title)"
                if desc_text and not re.match(r'^latest updates of\s*\(', desc_text, re.IGNORECASE):
                    metadata['description'] = desc_text

            ch_img_url = channel.find('image/url')
            if ch_img_url is not None and ch_img_url.text and ch_img_url.text.strip():
                metadata['cover_url'] = urljoin(self.BASE_URL, ch_img_url.text.strip())

            # Check optional author tags (<dc:creator>, <managingEditor>, <author>)
            for child in channel:
                tag_local = child.tag.split('}')[-1].lower()
                if tag_local in ('creator', 'managingeditor', 'author') and child.text and child.text.strip():
                    metadata['author'] = child.text.strip()
                    break

        story_title_prefix = metadata.get('title')
        items = root.findall('.//item')
        parsed_entries = []
        for pos, item in enumerate(items):
            link_el = item.find('link')
            guid_el = item.find('guid')
            raw_link = (
                (link_el.text.strip() if link_el is not None and link_el.text else '')
                or (guid_el.text.strip() if guid_el is not None and guid_el.text else '')
            )
            if not raw_link:
                continue

            chapter_url = self.normalize_chapter_url(urljoin(self.BASE_URL, raw_link))
            title_el = item.find('title')
            title = title_el.text.strip() if title_el is not None and title_el.text else ''
            # Royal Road RSS item titles are prefixed with "<Story Title> - <Chapter Title>"
            if title and story_title_prefix:
                prefix_pattern = rf'^{re.escape(story_title_prefix)}\s*-\s*'
                stripped_title = re.sub(prefix_pattern, '', title, count=1, flags=re.IGNORECASE).strip()
                if stripped_title:
                    title = stripped_title
            if not title:
                cid = self.extract_chapter_id(chapter_url)
                title = f"Chapter {cid}" if cid else "Untitled Chapter"

            published_date = None
            pub_el = item.find('pubDate')
            if pub_el is not None and pub_el.text and pub_el.text.strip():
                try:
                    dt = parsedate_to_datetime(pub_el.text.strip())
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    else:
                        dt = dt.astimezone(timezone.utc)
                    published_date = dt
                except Exception:
                    published_date = None

            parsed_entries.append({
                'title': title,
                'url': chapter_url,
                'published_date': published_date,
                '_pos': pos,
            })

        # RSS feeds are typically newest-first; sort chronologically (oldest first)
        # using published_date when present, falling back to reverse feed order.
        if any(e['published_date'] is not None for e in parsed_entries):
            parsed_entries.sort(
                key=lambda e: (
                    e['published_date'].replace(tzinfo=None) if e['published_date'] else datetime.min,
                    -e['_pos'],
                )
            )
        else:
            parsed_entries.reverse()

        chapters = [
            {
                'title': e['title'],
                'url': e['url'],
                'published_date': e['published_date'],
            }
            for e in parsed_entries
        ]
        return {'metadata': metadata, 'chapters': chapters}

    def _parse_rss_feed(self, xml_text: str, url: str = "") -> List[Dict]:
        """Parses a Royal Road RSS syndication feed into chronological chapter dicts."""
        return self._parse_rss_feed_full(xml_text, url=url)['chapters']

    def get_feed_updates(self, url: str) -> Optional[Dict]:
        """
        Fetches Royal Road's official per-fiction RSS syndication feed
        (https://www.royalroad.com/fiction/syndication/<id>) and returns
        both channel metadata and recent chapters.
        """
        if not self._rss_enabled():
            return None
        rss_url = self.get_rss_url(url)
        if not rss_url:
            return None
        # Separate rate-limit bucket: page/chapter blocks must not stop feed-based update checks.
        response = self.requester.get(rss_url, source_key=self.feed_source_key)
        # Decode raw bytes with utf-8-sig so a UTF-8 BOM + missing charset header
        # does not get misdecoded as ISO-8859-1 ("ï»¿") by requests.
        raw_bytes = getattr(response, 'content', None)
        if isinstance(raw_bytes, (bytes, bytearray)) and raw_bytes:
            xml_text = raw_bytes.decode('utf-8-sig', errors='replace')
        else:
            xml_text = getattr(response, 'text', '') or ''
        return self._parse_rss_feed_full(xml_text, url=rss_url)

    def check_updates_via_feed(self, url: str) -> Optional[List[Dict]]:
        """
        Checks for recent chapters via Royal Road's official per-fiction RSS syndication
        feed (https://www.royalroad.com/fiction/syndication/<id>).
        """
        feed_data = self.get_feed_updates(url)
        if not isinstance(feed_data, dict):
            return None
        return feed_data.get('chapters', [])

    def _parse_chapter_content_soup(self, soup: BeautifulSoup) -> str:
        content_div = soup.select_one('.chapter-inner')
        if not content_div:
            content_div = soup.select_one('.content')

        if content_div:
            # Remove elements with hidden classes
            self.remove_hidden_elements(soup, content_div)

            # Remove scripts and styles
            for tag in content_div(['script', 'style']):
                tag.decompose()

            # Remove known unwanted elements
            for tag in content_div.select('.nav-buttons, .author-note-portlet'):
                tag.decompose()

            # Remove specific text patterns
            unwanted_phrases = ['Next Chapter', 'Previous Chapter', 'Support the Author', 'Donate', 'Patreon', 'Ko-fi']

            # Find candidate elements to remove based on text
            candidates = []
            for text_node in content_div.find_all(string=True):
                if any(phrase in text_node for phrase in unwanted_phrases):
                    parent = text_node.parent
                    if parent and parent != content_div:
                        candidates.append(parent)

            # Remove unique candidates
            for element in set(candidates):
                # Check if element is still in tree
                if element.parent:
                    text = element.get_text(strip=True)
                    if element.name == 'a':
                        if any(phrase in text for phrase in unwanted_phrases):
                            element.decompose()
                    elif element.name in ['p', 'div', 'span', 'strong', 'em']:
                        classes = element.get('class', [])
                        # Handle partial match for portlet classes (e.g. author-note-portlet)
                        if classes and any('portlet' in cls for cls in classes):
                            element.decompose()
                        elif len(text) < 100:
                            # Avoid removing dialogue which usually contains quotes
                            if '"' in text or '“' in text or '”' in text:
                                continue

                            if any(phrase in text for phrase in unwanted_phrases):
                                element.decompose()

            # Return inner HTML
            return content_div.decode_contents()

        return ""

    def get_chapter_content(self, chapter_url: str) -> str:
        response = self.requester.get(chapter_url)
        soup = BeautifulSoup(response.text, 'html.parser')
        self._raise_if_challenge_page(soup, chapter_url)
        return self._parse_chapter_content_soup(soup)

    def parse_clipped_page(self, url: str, html_content: str) -> Optional[Dict]:
        """Parses a Royal Road chapter or fiction page clipped directly from the user's browser."""
        soup = BeautifulSoup(html_content, 'html.parser')
        self._raise_if_challenge_page(soup, url)

        fiction_id = self.extract_fiction_id(url)
        chapter_id = self.extract_chapter_id(url)
        is_chapter_page = bool(chapter_id) or bool(soup.select_one('.chapter-inner'))

        if is_chapter_page:
            # Extract chapter title before mutating soup
            title_tag = soup.select_one('.fic-header h1') or soup.find('h1')
            chapter_title = title_tag.get_text(strip=True) if title_tag else None

            # Extract story link and title from chapter header
            story_url = None
            story_title = None
            story_link = None
            for selector in ('.fic-header h2 a[href*="/fiction/"]', '.fic-header a[href*="/fiction/"]', 'h2 a[href*="/fiction/"]'):
                for candidate in soup.select(selector):
                    href = candidate.get('href', '')
                    if '/chapter/' not in href.lower():
                        story_link = candidate
                        break
                if story_link:
                    break

            if story_link:
                story_url = self.normalize_story_url(urljoin(self.BASE_URL, story_link['href']))
                link_text = story_link.get_text(strip=True)
                if link_text:
                    story_title = link_text

            if not story_url:
                story_url = self.normalize_story_url(url)

            if not story_title:
                h2_tag = soup.select_one('.fic-header h2')
                if h2_tag:
                    story_title = h2_tag.get_text(strip=True)

            # Fallback parsing of <title>: "Chapter Title - Story Title | Royal Road"
            doc_title = soup.title.get_text(strip=True) if soup.title else ''
            doc_title_clean = re.sub(r'\s*\|\s*Royal\s*Road\s*$', '', doc_title, flags=re.IGNORECASE).strip()
            if doc_title_clean and ' - ' in doc_title_clean:
                parts = doc_title_clean.rsplit(' - ', 1)
                if not chapter_title:
                    chapter_title = parts[0].strip()
                if not story_title:
                    story_title = parts[1].strip()
            elif doc_title_clean and not chapter_title:
                chapter_title = doc_title_clean

            chapter_title = chapter_title or f"Chapter {chapter_id or ''}".strip()
            story_title = story_title or f"Royal Road Story {fiction_id or ''}".strip()

            # Extract author
            author = None
            author_link = soup.select_one('.fic-header h4 a') or soup.select_one('.fic-header a[href^="/profile/"]') or soup.select_one('a[href^="/profile/"]')
            if author_link:
                author = author_link.get_text(strip=True)
            if not author:
                meta_author = soup.find('meta', attrs={'name': 'author'})
                if meta_author and meta_author.get('content'):
                    author = meta_author['content'].strip()
            author = author or "Unknown Author"

            # Extract cover if present
            cover_url = None
            cover_img = soup.select_one('.fic-header img') or soup.select_one('img.thumbnail')
            if cover_img and cover_img.get('src'):
                cover_url = urljoin(self.BASE_URL, cover_img['src'])
            else:
                og_img = soup.find('meta', property='og:image')
                if og_img and og_img.get('content'):
                    cover_url = urljoin(self.BASE_URL, og_img['content'])

            # Extract published date if present
            published_date = None
            time_tag = soup.select_one('.chapter-header time[datetime]') or soup.select_one('time[datetime]')
            if time_tag and time_tag.has_attr('datetime'):
                try:
                    base_dt_str = time_tag['datetime'][:19]
                    published_date = datetime.strptime(base_dt_str, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                except Exception:
                    pass

            content = self._parse_chapter_content_soup(soup)
            if not content or not content.strip():
                raise ValueError("Could not find chapter content on this Royal Road page.")

            return {
                'page_type': 'chapter',
                'provider_key': self.key,
                'story_url': story_url,
                'story_id_hint': self.extract_fiction_id(story_url) or fiction_id,
                'story_metadata': {
                    'title': story_title,
                    'author': author,
                    'cover_url': cover_url,
                },
                'chapter': {
                    'title': chapter_title,
                    'url': self.normalize_chapter_url(url),
                    'chapter_id_hint': chapter_id,
                    'content': content,
                    'published_date': published_date,
                },
                'chapters': [],
            }

        # Otherwise treat as a Royal Road fiction overview page
        story_url = self.normalize_story_url(url)
        metadata = self._parse_metadata_soup(soup)
        chapters = self._parse_chapter_list_soup(soup)
        return {
            'page_type': 'story',
            'provider_key': self.key,
            'story_url': story_url,
            'story_id_hint': self.extract_fiction_id(story_url) or fiction_id,
            'story_metadata': metadata,
            'chapter': None,
            'chapters': chapters,
        }

    def search(self, query: str) -> List[Dict]:
        url = f"{self.BASE_URL}/fictions/search?title={query}"
        response = self.requester.get(url)
        soup = BeautifulSoup(response.text, 'html.parser')

        results = []
        for item in soup.select('.fiction-list-item'):
            title_tag = item.select_one('.fiction-title a')
            if not title_tag:
                continue

            title = title_tag.get_text(strip=True)
            story_url = urljoin(self.BASE_URL, title_tag['href'])

            author = "Unknown"
            # Look for author link
            for a in item.select('a'):
                if a.get('href', '').startswith('/profile/'):
                    author = a.get_text(strip=True)
                    break

            cover_url = None
            img = item.select_one('img')
            if img and img.has_attr('src'):
                src = img['src']
                if src.startswith('/'):
                    src = urljoin(self.BASE_URL, src)
                cover_url = src

            results.append({
                'title': title,
                'url': story_url,
                'author': author,
                'cover_url': cover_url,
                'provider': 'Royal Road'
            })

        return results
