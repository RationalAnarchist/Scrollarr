from bs4 import BeautifulSoup
from urllib.parse import urljoin, quote_plus
from typing import List, Dict
import re
from datetime import datetime
from abc import abstractmethod

from ...core_logic import BaseSource
from ...polite_requester import PoliteRequester

class XenForoSource(BaseSource):
    """
    Base class for XenForo forum sources (e.g. Questionable Questing, SpaceBattles).
    """
    BASE_URL = "" # Must be defined in subclass

    def __init__(self):
        self.requester = PoliteRequester(source_key=getattr(self, 'key', None) or None)

    @abstractmethod
    def identify(self, url: str) -> bool:
        pass

    @abstractmethod
    def _normalize_url(self, url: str) -> str:
        """
        Normalizes the URL to the base thread URL.
        """
        pass

    def _parse_metadata_soup(self, soup: BeautifulSoup) -> Dict:
        # Title
        title_tag = soup.find('h1', class_='p-title-value')
        title = title_tag.get_text(strip=True) if title_tag else "Unknown Title"

        # Author - usually in the "Thread starter" part or first post
        author = "Unknown Author"
        author_tag = soup.select_one('.p-description a.username')
        if not author_tag:
            first_post = soup.select_one('.message-userDetails .username')
            if first_post:
                author_tag = first_post

        if author_tag:
            author = author_tag.get_text(strip=True)

        description = "No description available."
        og_desc = soup.find('meta', property='og:description')
        if og_desc:
            description = og_desc.get('content', description)

        tags = []
        tag_list = soup.select('.tagList .tagItem')
        for tag in tag_list:
            tags.append(tag.get_text(strip=True))

        status = "Unknown"
        prefix_tag = soup.select_one('.labelLink')
        if prefix_tag:
            status_text = prefix_tag.get_text(strip=True)
            if 'Complete' in status_text:
                status = 'Completed'
            elif 'Ongoing' in status_text:
                status = 'Ongoing'

        cover_url = None

        return {
            'title': title,
            'author': author,
            'description': description,
            'cover_url': cover_url,
            'tags': ", ".join(tags) if tags else None,
            'rating': None,
            'language': 'English',
            'publication_status': status
        }

    def get_metadata(self, url: str) -> Dict:
        url = self._normalize_url(url)
        response = self.requester.get(url)
        soup = BeautifulSoup(response.text, 'html.parser')
        return self._parse_metadata_soup(soup)

    def normalize_chapter_url(self, url: str) -> str:
        """
        Normalizes XenForo chapter URLs to standard posts/ID/ permalinks.
        This prevents duplicate detection failures due to shifting page numbers.
        """
        post_id_match = re.search(r'post-(\d+)', url)
        if not post_id_match:
            post_id_match = re.search(r'posts/(\d+)', url)
        if post_id_match:
            return urljoin(self.BASE_URL, f"posts/{post_id_match.group(1)}/")
        return url

    def get_chapter_list(self, url: str, **kwargs) -> List[Dict]:
        url = self._normalize_url(url)
        # Construct threadmarks URL
        threadmarks_url = urljoin(url, 'threadmarks')

        # Optimization: Start from page X if we have many chapters
        last_chapter = kwargs.get('last_chapter')
        start_page = 1
        if last_chapter and last_chapter.get('index'):
            # Start from the page containing the last chapter, or the one before it to be safe.
            # Page size is usually 25.
            # (index - 1) // 25 + 1
            last_idx = last_chapter.get('index')
            start_page = max(1, (last_idx - 1) // 25 + 1)

        # If start_page > 1, append it to URL
        next_url = threadmarks_url
        if start_page > 1:
            next_url = f"{threadmarks_url}?page={start_page}"

        chapters = []
        current_page = start_page
        visited_urls = set()

        while next_url:
            if next_url in visited_urls:
                break
            visited_urls.add(next_url)

            response = self.requester.get(next_url)
            soup = BeautifulSoup(response.text, 'html.parser')

            # Parse chapters
            # Look for threadmark items
            items = soup.select('.structItem--threadmark')
            for i, item in enumerate(items):
                link = item.select_one('.structItem-title a')
                if link:
                    title = link.get_text(strip=True)
                    chapter_url = urljoin(self.BASE_URL, link['href'])

                    # Date
                    published_date = None
                    time_tag = item.select_one('time')
                    if time_tag:
                        try:
                            # XenForo time tags usually have data-time or datetime
                            if time_tag.has_attr('data-time'):
                                timestamp = float(time_tag['data-time'])
                                published_date = datetime.fromtimestamp(timestamp)
                            elif time_tag.has_attr('datetime'):
                                published_date = datetime.fromisoformat(time_tag['datetime'].replace('Z', '+00:00'))
                        except Exception:
                            pass

                    # Calculate global index
                    # (current_page - 1) * 25 + (i + 1)
                    global_index = (current_page - 1) * 25 + (i + 1)

                    chapters.append({
                        'title': title,
                        'url': self.normalize_chapter_url(chapter_url),
                        'published_date': published_date,
                        'index': global_index
                    })

            # Find next page
            next_link = soup.select_one('a.pageNav-jump--next')
            if next_link:
                next_url = urljoin(self.BASE_URL, next_link['href'])
                current_page += 1
            else:
                next_url = None

        return chapters

    def _parse_chapter_content_soup(self, soup: BeautifulSoup, chapter_url: str) -> str:
        post_id_match = re.search(r'post-(\d+)', chapter_url)
        if not post_id_match:
            post_id_match = re.search(r'posts/(\d+)', chapter_url)

        content_div = None
        if post_id_match:
            post_id = post_id_match.group(1)
            post_container = soup.find(id=f"js-post-{post_id}")
            if post_container:
                content_div = post_container.select_one('.bbWrapper')

        if not content_div:
            content_div = soup.select_one('.bbWrapper')

        if content_div:
            self.remove_hidden_elements(soup, content_div)
            for tag in content_div(['script', 'style']):
                tag.decompose()
            for tag in content_div.select('.bbCodeBlock-expandLink'):
                tag.decompose()
            return content_div.decode_contents()

        return ""

    def get_chapter_content(self, chapter_url: str) -> str:
        response = self.requester.get(chapter_url)
        soup = BeautifulSoup(response.text, 'html.parser')
        return self._parse_chapter_content_soup(soup, chapter_url)

    def parse_clipped_page(self, url: str, html_content: str):
        """Parses a XenForo thread post or threadmarks page clipped from the user's browser."""
        soup = BeautifulSoup(html_content, 'html.parser')
        story_url = self._normalize_url(url)
        metadata = self._parse_metadata_soup(soup)

        # Threadmarks listing page
        tm_items = soup.select('.structItem--threadmark')
        if tm_items and ('/threadmarks' in url.lower() or not soup.select_one('.bbWrapper')):
            chapters = []
            for item in tm_items:
                link = item.select_one('.structItem-title a')
                if not link or not link.has_attr('href'):
                    continue
                published_date = None
                time_tag = item.select_one('time')
                if time_tag:
                    try:
                        if time_tag.has_attr('data-time'):
                            published_date = datetime.fromtimestamp(float(time_tag['data-time']))
                        elif time_tag.has_attr('datetime'):
                            published_date = datetime.fromisoformat(time_tag['datetime'].replace('Z', '+00:00'))
                    except Exception:
                        pass
                chapters.append({
                    'title': link.get_text(strip=True),
                    'url': self.normalize_chapter_url(urljoin(self.BASE_URL, link['href'])),
                    'published_date': published_date,
                })
            return {
                'page_type': 'story',
                'provider_key': self.key,
                'story_url': story_url,
                'story_id_hint': None,
                'story_metadata': metadata,
                'chapter': None,
                'chapters': chapters,
            }

        # Single chapter/post page
        post_id_match = re.search(r'post-(\d+)', url) or re.search(r'posts/(\d+)', url)
        post_container = soup.find(id=f"js-post-{post_id_match.group(1)}") if post_id_match else soup.select_one('article.message')
        chap_title = None
        if post_container:
            tm_label = post_container.select_one('.threadmarkLabel')
            if tm_label:
                chap_title = tm_label.get_text(strip=True)
        chap_title = chap_title or metadata.get('title') or 'Clipped Chapter'

        content = self._parse_chapter_content_soup(soup, url)
        if not content or not content.strip():
            raise ValueError("Could not find post content on this forum page.")

        return {
            'page_type': 'chapter',
            'provider_key': self.key,
            'story_url': story_url,
            'story_id_hint': None,
            'story_metadata': metadata,
            'chapter': {
                'title': chap_title,
                'url': self.normalize_chapter_url(url),
                'chapter_id_hint': post_id_match.group(1) if post_id_match else None,
                'content': content,
                'published_date': None,
            },
            'chapters': [],
        }

    def search(self, query: str) -> List[Dict]:
        # Basic search implementation
        # /search/search?keywords={query}&title_only=1
        search_url = f"{self.BASE_URL}/search/search?keywords={quote_plus(query)}&title_only=1"

        # XenForo might require a POST or might redirect. Requests handles redirects.
        response = self.requester.get(search_url)
        soup = BeautifulSoup(response.text, 'html.parser')

        # Deduplication map: normalized_url -> result_dict
        unique_results = {}

        # Results are usually in ol.block-body with li.block-row
        rows = soup.select('.block-row')

        for row in rows:
            title_link = row.select_one('.contentRow-title a')
            if not title_link:
                continue

            title = title_link.get_text(" ", strip=True)
            raw_url = urljoin(self.BASE_URL, title_link['href'])

            # Ensure it's a thread
            if '/threads/' not in raw_url:
                continue

            # Clean URL to base thread URL for deduplication
            url = self._normalize_url(raw_url)

            # Author
            # Search results show the author of the *post* that matched, not necessarily the thread starter.
            # However, usually the meta line says "Thread by: [User]" or similar if it's the thread.
            # But in search results for posts, it might say "Post by: [User]".
            # We want the thread starter.
            # Look for "Thread by: " in contentRow-minor
            minor_text = row.select_one('.contentRow-minor')
            author = "Unknown"

            if minor_text:
                # Attempt to parse "Thread by" if available
                for node in minor_text.find_all(string=True):
                    if "Thread by" in node:
                         next_link = node.find_next('a', class_='username')
                         if next_link:
                             author = next_link.get_text(strip=True)
                             break

            # Snippet
            snippet = ""
            snippet_div = row.select_one('.contentRow-snippet')
            if snippet_div:
                snippet = snippet_div.get_text(strip=True)

            if url not in unique_results:
                unique_results[url] = {
                    'title': title,
                    'url': url,
                    'author': author,
                    'description': snippet,
                    'provider': self.name
                }
            elif unique_results[url]['author'] == "Unknown" and author != "Unknown":
                unique_results[url]['author'] = author

        results = list(unique_results.values())

        # Post-processing: If author is still "Unknown", fetch metadata for top results
        # Limit to top 5 to avoid spamming
        for res in results[:5]:
            if res['author'] == "Unknown":
                try:
                    meta = self.get_metadata(res['url'])
                    res['author'] = meta.get('author', 'Unknown')
                except Exception:
                    pass

        return results
