from bs4 import BeautifulSoup
from urllib.parse import urljoin, quote
from typing import List, Dict, Optional
import re
from datetime import datetime

from ..core_logic import BaseSource
from ..polite_requester import PoliteRequester

class AO3Source(BaseSource):
    BASE_URL = "https://archiveofourown.org"
    key = "ao3"
    name = "Archive of Our Own"

    def __init__(self):
        self.requester = PoliteRequester(source_key=self.key)
        # Always set view_adult cookie to bypass adult content warnings
        self.requester.set_cookies({'view_adult': 'true'})

    def identify(self, url: str) -> bool:
        return 'archiveofourown.org' in url

    @staticmethod
    def extract_fiction_id(url: str) -> Optional[str]:
        if not url:
            return None
        m = re.search(r'/works/(\d+)', url)
        return m.group(1) if m else None

    @staticmethod
    def extract_chapter_id(url: str) -> Optional[str]:
        if not url:
            return None
        m = re.search(r'/chapters/(\d+)', url)
        return m.group(1) if m else None

    def normalize_story_url(self, url: str) -> str:
        """Canonicalizes AO3 chapter/work URLs to https://archiveofourown.org/works/{work_id}."""
        if not url:
            return url
        work_id = self.extract_fiction_id(url)
        if work_id:
            return f"{self.BASE_URL}/works/{work_id}"
        return url

    def normalize_chapter_url(self, url: str) -> str:
        """Canonicalizes AO3 chapter URLs, stripping query params (e.g. view_adult) and anchors."""
        if not url:
            return url
        work_id = self.extract_fiction_id(url)
        chap_id = self.extract_chapter_id(url)
        if work_id and chap_id:
            return f"{self.BASE_URL}/works/{work_id}/chapters/{chap_id}"
        if work_id:
            return f"{self.BASE_URL}/works/{work_id}"
        return url

    def _parse_metadata_soup(self, soup: BeautifulSoup) -> Dict:
        # Title
        title_tag = soup.select_one('h2.title.heading')
        title = title_tag.get_text(strip=True) if title_tag else "Unknown Title"

        # Author
        author_tag = soup.select_one('h3.byline.heading')
        author = "Unknown Author"
        if author_tag:
            author_links = author_tag.find_all('a', href=True)
            if author_links:
                author = ", ".join([a.get_text(strip=True) for a in author_links])
            else:
                author = author_tag.get_text(strip=True)

        # Description
        description_div = soup.select_one('blockquote.userstuff.summary')
        description = description_div.get_text("\n", strip=True) if description_div else "No description available."

        # Cover (AO3 doesn't have standard covers, leaving None)
        cover_url = None

        # Tags
        tags = []
        # Fandoms
        for t in soup.select('dd.fandom.tags li a.tag'):
            tags.append(t.get_text(strip=True))

        # Freeform (Additional Tags)
        for t in soup.select('dd.freeform.tags li a.tag'):
            tags.append(t.get_text(strip=True))

        # Rating
        rating = None
        rating_tag = soup.select_one('dd.rating.tags li a.tag')
        if rating_tag:
            rating = rating_tag.get_text(strip=True)

        # Language
        language = "English"
        language_dd = soup.select_one('dd.language')
        if language_dd:
            language = language_dd.get_text(strip=True)

        # Status & Chapter Count
        publication_status = "Unknown"
        chapter_count = None
        chapters_dd = soup.select_one('dd.chapters')
        if chapters_dd:
            chapter_text = chapters_dd.get_text(strip=True)
            # Format: "X/Y" or "X/?"
            if '/' in chapter_text:
                current, total = chapter_text.split('/', 1)
                try:
                    chapter_count = int(current.replace(',', '').strip())
                except ValueError:
                    chapter_count = None
                if total == '?':
                    publication_status = "Ongoing"
                elif current == total:
                    publication_status = "Completed"
                else:
                    publication_status = "Ongoing"

        # Sometimes stats has "Completed: YYYY-MM-DD"
        status_dt = soup.find('dt', class_='status')
        if status_dt and 'Completed' in status_dt.get_text(strip=True):
             publication_status = "Completed"

        return {
            'title': title,
            'author': author,
            'description': description,
            'cover_url': cover_url,
            'tags': ", ".join(tags) if tags else None,
            'rating': rating,
            'language': language,
            'publication_status': publication_status,
            'chapter_count': chapter_count,
        }

    def get_metadata(self, url: str) -> Dict:
        canonical_url = self.normalize_story_url(url)
        response = self.requester.get(canonical_url)
        soup = BeautifulSoup(response.text, 'html.parser')
        return self._parse_metadata_soup(soup)

    def get_chapter_list(self, url: str, **kwargs) -> List[Dict]:
        # Handle /chapters/ urls by converting to work url
        work_id_match = re.search(r'/works/(\d+)', url)
        if not work_id_match:
             return []

        work_id = work_id_match.group(1)
        navigate_url = f"{self.BASE_URL}/works/{work_id}/navigate"

        # We need to be careful. If the work is locked, we might get a redirect to login.
        # PoliteRequester raises error on bad status, but redirect to login is usually 302 then 200.
        # But we assume public works for now.

        response = self.requester.get(navigate_url)
        soup = BeautifulSoup(response.text, 'html.parser')

        chapters = []
        # AO3 navigate page lists chapters in an ordered list
        chapter_list = soup.select('ol.chapter.index li')

        if chapter_list:
            for li in chapter_list:
                link = li.find('a', href=True)

                published_date = None
                date_span = li.find('span', class_='datetime')
                if date_span:
                    text = date_span.get_text(strip=True)
                    # format usually (YYYY-MM-DD)
                    text = text.strip("()")
                    try:
                        published_date = datetime.strptime(text, "%Y-%m-%d")
                    except Exception:
                        pass

                if link:
                    title = link.get_text(strip=True)
                    chapter_url = urljoin(self.BASE_URL, link['href'])

                    chapters.append({
                        'title': title,
                        'url': chapter_url,
                        'published_date': published_date
                    })

        if not chapters:
            # Fallback: assume single chapter work or navigation page failed (e.g. oneshot)
            work_url = f"https://archiveofourown.org/works/{work_id}"

            # Reuse already-fetched metadata when available to avoid an extra AO3 request.
            provided_metadata = kwargs.get('metadata')
            if isinstance(provided_metadata, dict) and provided_metadata.get('title'):
                chapters.append({
                    'title': provided_metadata.get('title', 'Chapter 1'),
                    'url': work_url
                })
            else:
                try:
                    metadata = self.get_metadata(work_url)
                    chapters.append({
                        'title': metadata.get('title', 'Chapter 1'),
                        'url': work_url
                    })
                except Exception:
                    pass

        return chapters

    def _clean_content_div(self, soup: BeautifulSoup, content_div) -> str:
        """Applies standard AO3 HTML cleanup to a chapter's userstuff element."""
        if not content_div:
            return ""
        self.remove_hidden_elements(soup, content_div)
        for tag in content_div(['script', 'style']):
            tag.decompose()
        h3 = content_div.find('h3', string="Chapter Text")
        if h3:
            h3.decompose()
        return content_div.decode_contents()

    def _parse_navigate_soup(self, soup: BeautifulSoup) -> List[Dict]:
        chapters = []
        chapter_list = soup.select('ol.chapter.index li')
        for li in chapter_list:
            link = li.find('a', href=True)
            published_date = None
            date_span = li.find('span', class_='datetime')
            if date_span:
                text = date_span.get_text(strip=True).strip("()")
                try:
                    published_date = datetime.strptime(text, "%Y-%m-%d")
                except Exception:
                    pass
            if link:
                title = link.get_text(strip=True)
                chapter_url = self.normalize_chapter_url(urljoin(self.BASE_URL, link['href']))
                chapters.append({
                    'title': title,
                    'url': chapter_url,
                    'published_date': published_date,
                })
        return chapters

    def _parse_chapter_content_soup(self, soup: BeautifulSoup) -> str:
        content_div = soup.select_one('div#chapters div.userstuff')
        if not content_div:
            content_div = soup.select_one('div#chapters')
        if not content_div:
            content_div = soup.select_one('div.userstuff')
        return self._clean_content_div(soup, content_div)

    def get_chapter_content(self, chapter_url: str) -> str:
        response = self.requester.get(chapter_url)
        soup = BeautifulSoup(response.text, 'html.parser')
        return self._parse_chapter_content_soup(soup)

    def parse_clipped_page(self, url: str, html_content: str) -> Optional[Dict]:
        """
        Parses an AO3 chapter page, full-work page (?view_full_work=true), or
        chapter index (/navigate) page clipped directly from the user's browser,
        reusing AO3Source's standard metadata and chapter extraction logic.
        """
        soup = BeautifulSoup(html_content, 'html.parser')
        story_url = self.normalize_story_url(url)
        work_id = self.extract_fiction_id(url)

        # 1. /navigate chapter index page
        if '/navigate' in url.lower() or soup.select('ol.chapter.index li'):
            chapters = self._parse_navigate_soup(soup)
            nav_heading = soup.select_one('h2.heading a[href*="/works/"]')
            story_title = nav_heading.get_text(strip=True) if nav_heading else "Unknown Title"
            author_link = soup.select_one('h2.heading a[rel="author"]')
            author = author_link.get_text(strip=True) if author_link else "Unknown Author"
            return {
                'page_type': 'story',
                'provider_key': self.key,
                'story_url': story_url,
                'story_id_hint': work_id,
                'story_metadata': {
                    'title': story_title,
                    'author': author,
                },
                'chapter': None,
                'chapters': chapters,
            }

        metadata = self._parse_metadata_soup(soup)

        # 2. Full-work view with multiple chapter divs (?view_full_work=true)
        chapter_divs = soup.select('div#chapters > div.chapter')
        if len(chapter_divs) > 1:
            extracted_chapters = []
            for pos, chap_div in enumerate(chapter_divs, start=1):
                title_h3 = chap_div.select_one('div.chapter.preface h3.title') or chap_div.select_one('h3.title')
                chap_title = " ".join(title_h3.get_text().split()) if title_h3 else f"Chapter {pos}"
                title_link = title_h3.find('a', href=True) if title_h3 else None
                if title_link:
                    chap_url = self.normalize_chapter_url(urljoin(self.BASE_URL, title_link['href']))
                else:
                    chap_url = f"{story_url}#chapter-{pos}"

                content_div = chap_div.select_one('div.userstuff')
                cleaned = self._clean_content_div(soup, content_div)
                if cleaned and cleaned.strip():
                    extracted_chapters.append({
                        'title': chap_title,
                        'url': chap_url,
                        'chapter_id_hint': self.extract_chapter_id(chap_url),
                        'content': cleaned,
                        'index': pos,
                        'published_date': None,
                    })

            if extracted_chapters:
                return {
                    'page_type': 'chapters',
                    'provider_key': self.key,
                    'story_url': story_url,
                    'story_id_hint': work_id,
                    'story_metadata': metadata,
                    'chapter': None,
                    'chapters': extracted_chapters,
                }

        # 3. Single chapter page (or single-chapter oneshot)
        chap_title = None
        chap_url = self.normalize_chapter_url(url)

        title_h3 = soup.select_one('div#chapters div.chapter.preface h3.title') or soup.select_one('div#chapters h3.title')
        if title_h3:
            chap_title = " ".join(title_h3.get_text().split())
            title_link = title_h3.find('a', href=True)
            if title_link and '/chapters/' in title_link['href']:
                chap_url = self.normalize_chapter_url(urljoin(self.BASE_URL, title_link['href']))

        if not chap_title:
            selected_opt = soup.select_one('select#selected_id option[selected]')
            if selected_opt:
                chap_title = selected_opt.get_text(strip=True)

        if not chap_title:
            chap_title = metadata.get('title') if metadata.get('title') != "Unknown Title" else "Chapter 1"

        content = self._parse_chapter_content_soup(soup)
        if not content or not content.strip():
            raise ValueError("Could not find chapter content on this AO3 page.")

        return {
            'page_type': 'chapter',
            'provider_key': self.key,
            'story_url': story_url,
            'story_id_hint': work_id,
            'story_metadata': metadata,
            'chapter': {
                'title': chap_title,
                'url': chap_url,
                'chapter_id_hint': self.extract_chapter_id(chap_url),
                'content': content,
                'published_date': None,
            },
            'chapters': [],
        }

    def get_batch_chapter_contents(self, story_url: str, chapters: List[Dict]) -> Optional[Dict[str, str]]:
        """
        Fetches the entire AO3 work in ONE HTTP request via `?view_full_work=true`
        and splits it back into individual chapter HTML strings matched by chapter URL
        (or 1-based chapter index). Returns None if fewer than 2 chapters are requested.
        """
        if not chapters or len(chapters) < 2:
            return None

        work_id_match = re.search(r'/works/(\d+)', story_url or '')
        if not work_id_match:
            return None

        work_id = work_id_match.group(1)
        full_work_url = f"{self.BASE_URL}/works/{work_id}?view_full_work=true"

        response = self.requester.get(full_work_url)
        soup = BeautifulSoup(response.text, 'html.parser')

        # Build lookup maps from the requested chapters
        requested_by_chap_id = {}
        requested_by_url = {}
        requested_by_index = {}
        for ch in chapters:
            ch_url = ch.get('url') or ch.get('source_url')
            if not ch_url:
                continue
            requested_by_url[ch_url] = ch_url
            m = re.search(r'/chapters/(\d+)', ch_url)
            if m:
                requested_by_chap_id[m.group(1)] = ch_url
            idx = ch.get('index')
            if idx is not None:
                requested_by_index[int(idx)] = ch_url

        results: Dict[str, str] = {}
        chapter_divs = soup.select('div#chapters > div.chapter')

        for pos, chap_div in enumerate(chapter_divs, start=1):
            # 1. Try matching by chapter link href inside preface (most exact)
            matched_url = None
            title_link = chap_div.select_one('div.chapter.preface h3.title a[href*="/chapters/"]')
            if not title_link:
                title_link = chap_div.select_one('h3.title a[href*="/chapters/"]')
            if title_link and title_link.has_attr('href'):
                m = re.search(r'/chapters/(\d+)', title_link['href'])
                if m and m.group(1) in requested_by_chap_id:
                    matched_url = requested_by_chap_id[m.group(1)]
                else:
                    abs_url = urljoin(self.BASE_URL, title_link['href'])
                    if abs_url in requested_by_url:
                        matched_url = requested_by_url[abs_url]

            # 2. Fallback: match by id="chapter-N" or 1-based position
            if not matched_url:
                chap_num = pos
                div_id = chap_div.get('id', '')
                id_match = re.match(r'^chapter-(\d+)$', div_id)
                if id_match:
                    chap_num = int(id_match.group(1))
                if chap_num in requested_by_index:
                    matched_url = requested_by_index[chap_num]

            if not matched_url:
                continue

            content_div = chap_div.select_one('div.userstuff')
            cleaned = self._clean_content_div(soup, content_div)
            if cleaned and cleaned.strip():
                results[matched_url] = cleaned

        return results if results else None

    def set_config(self, config: Dict):
        if not config:
            return

        # Look for cookies
        cookies = {}
        # Try 'cookies' key first (JSON object)
        c = config.get('cookies')
        if c:
            if isinstance(c, dict):
                cookies = c
            elif isinstance(c, str):
                # Try to parse string "key=value; key2=value2"
                try:
                    for pair in c.split(';'):
                        if '=' in pair:
                            k, v = pair.strip().split('=', 1)
                            cookies[k] = v
                except Exception:
                    pass

        # Always ensure view_adult is true, even if other cookies are provided
        cookies['view_adult'] = 'true'

        if cookies:
            self.requester.set_cookies(cookies)

    def search(self, query: str) -> List[Dict]:
        encoded_query = quote(query)
        url = f"{self.BASE_URL}/works/search?work_search[query]={encoded_query}"

        try:
            response = self.requester.get(url)
        except Exception as e:
            # Check for Cloudflare/Auth errors
            if hasattr(e, 'response') and e.response is not None:
                if e.response.status_code in [403, 503]:
                    print(f"AO3 Search blocked (Status {e.response.status_code}). Check cookies.")
            return []

        soup = BeautifulSoup(response.text, 'html.parser')

        results = []
        for item in soup.select('li.work.blurb'):
            # Title
            title_tag = item.select_one('h4.heading a[href^="/works/"]')
            if not title_tag:
                continue

            title = title_tag.get_text(strip=True)
            story_url = urljoin(self.BASE_URL, title_tag['href'])

            # Author
            author_tag = item.select_one('h4.heading a[rel="author"]')
            author = "Anonymous"
            if author_tag:
                 author = author_tag.get_text(strip=True)
            else:
                 h4 = item.select_one('h4.heading')
                 if h4 and "Anonymous" in h4.get_text():
                     author = "Anonymous"

            results.append({
                'title': title,
                'url': story_url,
                'author': author,
                'cover_url': None,
                'provider': 'Archive of Our Own'
            })

        return results
