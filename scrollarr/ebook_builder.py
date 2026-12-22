import os
import shutil
import html
from ebooklib import epub
from typing import List, Dict, Optional
import urllib.parse
from bs4 import BeautifulSoup
import re
from pathlib import Path
from .library_manager import LibraryManager

# ReportLab imports for PDF generation
try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, LETTER, A5, LEGAL, B5
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak, Image
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_JUSTIFY, TA_CENTER
    from reportlab.lib.units import inch
    ReportLabImage = Image
    HAS_REPORTLAB = True
except ImportError:
    HAS_REPORTLAB = False
    print("Warning: ReportLab not installed. PDF generation will be disabled.")

_SITE_DISPLAY_NAMES = {
    'royalroad.com': 'Royal Road',
    'archiveofourown.org': 'Archive of Our Own',
    'scribblehub.com': 'Scribble Hub',
    'fanfiction.net': 'FanFiction.net',
    'forums.spacebattles.com': 'SpaceBattles',
    'forums.sufficientvelocity.com': 'Sufficient Velocity',
    'forum.questionablequesting.com': 'Questionable Questing',
    'patreon.com': 'Patreon',
    'wattpad.com': 'Wattpad',
    'inkitt.com': 'Inkitt',
    'tapas.io': 'Tapas',
    'webnovel.com': 'WebNovel',
}

_SOURCE_FOOTER_CSS = """
.scrollarr-source-footer {
    margin-top: 2em;
    padding-top: 0.75em;
    border-top: 1px solid #cccccc;
    font-size: 0.85em;
    color: #666666;
    text-align: center;
}
.scrollarr-source-footer a {
    color: inherit;
    text-decoration: underline;
}
"""


def _is_http_url(url: Optional[str]) -> bool:
    if not isinstance(url, str):
        return False
    url = url.strip()
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in ('http', 'https') and bool(parsed.netloc)
    except Exception:
        return False


def _format_site_name(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or '').lower()
    except Exception:
        host = ''
    if host.startswith('www.'):
        host = host[4:]
    if host in _SITE_DISPLAY_NAMES:
        return _SITE_DISPLAY_NAMES[host]
    for domain, label in _SITE_DISPLAY_NAMES.items():
        if host.endswith('.' + domain):
            return label
    return host or 'original site'


def _build_epub_source_footer(chapter_url: Optional[str], story_url: Optional[str]) -> str:
    c_url = chapter_url.strip() if _is_http_url(chapter_url) else None
    s_url = story_url.strip() if _is_http_url(story_url) else None
    if not c_url and not s_url:
        return ''

    site_name = html.escape(_format_site_name(c_url or s_url))
    if c_url and s_url and c_url.rstrip('/') != s_url.rstrip('/'):
        return (
            f'<div class="scrollarr-source-footer">'
            f'<p><a href="{html.escape(c_url, quote=True)}">View chapter on {site_name}</a>'
            f' &#183; <a href="{html.escape(s_url, quote=True)}">Story page</a></p>'
            f'</div>'
        )
    if c_url:
        return (
            f'<div class="scrollarr-source-footer">'
            f'<p><a href="{html.escape(c_url, quote=True)}">View chapter on {site_name}</a></p>'
            f'</div>'
        )
    return (
        f'<div class="scrollarr-source-footer">'
        f'<p><a href="{html.escape(s_url, quote=True)}">View story on {site_name}</a></p>'
        f'</div>'
    )


def _build_pdf_source_footer(chapter_url: Optional[str], story_url: Optional[str]) -> str:
    c_url = chapter_url.strip() if _is_http_url(chapter_url) else None
    s_url = story_url.strip() if _is_http_url(story_url) else None
    if not c_url and not s_url:
        return ''

    site_name = html.escape(_format_site_name(c_url or s_url))
    if c_url and s_url and c_url.rstrip('/') != s_url.rstrip('/'):
        return (
            f'<a href="{html.escape(c_url, quote=True)}" color="#4a6fa5"><u>View chapter on {site_name}</u></a>'
            f' · <a href="{html.escape(s_url, quote=True)}" color="#4a6fa5"><u>Story page</u></a>'
        )
    if c_url:
        return f'<a href="{html.escape(c_url, quote=True)}" color="#4a6fa5"><u>View chapter on {site_name}</u></a>'
    return f'<a href="{html.escape(s_url, quote=True)}" color="#4a6fa5"><u>View story on {site_name}</u></a>'

class EbookBuilder:
    def __init__(self):
        self.library_manager = LibraryManager()

    def make_epub(self, title: str, author: str, chapters: List[Dict[str, str]], output_path: str, cover_path: Optional[str] = None, css: Optional[str] = None, images: List[str] = None, story_url: Optional[str] = None, include_source_links: bool = True):
        """
        Generates an EPUB file from story metadata and chapter content.
        """
        book = epub.EpubBook()

        # Set metadata
        book.set_identifier(title.lower().replace(' ', '_'))
        book.set_title(title)
        book.set_language('en')
        book.add_author(author)
        if _is_http_url(story_url):
            book.add_metadata('DC', 'source', story_url.strip())

        # Set cover if provided
        if cover_path and os.path.exists(cover_path):
            try:
                with open(cover_path, 'rb') as f:
                    cover_content = f.read()
                # Infer image type from extension
                file_name = os.path.basename(cover_path)
                book.set_cover(file_name, cover_content)
            except Exception as e:
                print(f"Warning: Could not set cover image. Error: {e}")

        # Add images
        if images:
            for img_path in images:
                try:
                    filename = os.path.basename(img_path)
                    with open(img_path, 'rb') as f:
                        img_content = f.read()

                    epub_img = epub.EpubImage()
                    epub_img.file_name = f"images/{filename}"

                    # Detect mime type
                    ext = filename.split('.')[-1].lower()
                    mime = 'image/jpeg'
                    if ext == 'png': mime = 'image/png'
                    elif ext == 'gif': mime = 'image/gif'
                    elif ext == 'webp': mime = 'image/webp'

                    epub_img.media_type = mime
                    epub_img.content = img_content
                    book.add_item(epub_img)
                except Exception as e:
                    print(f"Error adding image {img_path}: {e}")

        # Define CSS style
        base_style = css if css else 'body { font-family: Times, Times New Roman, serif; }'
        style = f"{base_style}\n{_SOURCE_FOOTER_CSS}"
        nav_css = epub.EpubItem(uid="style_nav", file_name="style/nav.css", media_type="text/css", content=style)
        book.add_item(nav_css)

        # Add chapters
        epub_chapters = []
        for i, chapter_data in enumerate(chapters):
            chapter_title = chapter_data.get('title', f'Chapter {i+1}')
            chapter_content = chapter_data.get('content', '')
            chapter_url = chapter_data.get('url')

            # Create chapter file name
            file_name = f'chapter_{i+1}.xhtml'

            footer_html = _build_epub_source_footer(chapter_url, story_url) if include_source_links else ''
            c = epub.EpubHtml(title=chapter_title, file_name=file_name, lang='en')
            c.content = f'<h1>{html.escape(str(chapter_title))}</h1>{chapter_content}{footer_html}'
            c.add_item(nav_css)

            book.add_item(c)
            epub_chapters.append(c)

        # Define Table of Contents
        book.toc = tuple(epub_chapters)

        # Add default NCX and Nav file
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())

        # Basic spine
        book.spine = ['nav'] + epub_chapters

        # Write to file
        try:
            epub.write_epub(output_path, book, {})
            print(f"EPUB generated at: {output_path}")
        except Exception as e:
            print(f"Error generating EPUB: {e}")
            raise e

    def make_pdf(self, title: str, author: str, chapters: List[Dict[str, str]], output_path: str, cover_path: Optional[str] = None, css: Optional[str] = None, page_size: str = 'A4', story_url: Optional[str] = None, include_source_links: bool = True):
        """
        Generates a PDF file using ReportLab.
        """
        if not HAS_REPORTLAB:
            raise ImportError("ReportLab is not installed. Cannot generate PDF.")

        # Determine page size
        size_map = {
            'A4': A4,
            'LETTER': LETTER,
            'A5': A5,
            'LEGAL': LEGAL,
            'B5': B5,
            '6X9': (6 * inch, 9 * inch),
            '5X8': (5 * inch, 8 * inch)
        }

        ps = size_map.get(page_size.upper(), A4)

        doc = SimpleDocTemplate(output_path, pagesize=ps,
                                rightMargin=72, leftMargin=72,
                                topMargin=72, bottomMargin=72)

        Story = []
        styles = getSampleStyleSheet()
        styles.add(ParagraphStyle(name='Justify', alignment=TA_JUSTIFY))
        styles.add(ParagraphStyle(name='ChapterTitle', parent=styles['Heading1'], alignment=TA_CENTER, spaceAfter=20))
        styles.add(ParagraphStyle(
            name='SourceFooter',
            parent=styles['Normal'],
            alignment=TA_CENTER,
            fontSize=8.5,
            leading=11,
            textColor=colors.grey,
            spaceBefore=16,
        ))

        # Title Page
        if cover_path and os.path.exists(cover_path):
            try:
                # Add cover image scaled to fit page width roughly
                im = ReportLabImage(cover_path, width=400, height=600, kind='proportional') # Basic scaling
                Story.append(im)
                Story.append(PageBreak())
            except Exception as e:
                print(f"Warning: Could not add cover to PDF: {e}")

        Story.append(Paragraph(html.escape(str(title)), styles['Title']))
        Story.append(Spacer(1, 12))
        Story.append(Paragraph(f"By {html.escape(str(author))}", styles['Normal']))
        if include_source_links and _is_http_url(story_url):
            Story.append(Spacer(1, 12))
            Story.append(Paragraph(_build_pdf_source_footer(None, story_url), styles['SourceFooter']))
        Story.append(PageBreak())

        # Chapters
        for i, chapter_data in enumerate(chapters):
            chapter_title = chapter_data.get('title', f'Chapter {i+1}')
            chapter_content = chapter_data.get('content', '')

            # Add Chapter Title
            Story.append(Paragraph(chapter_title, styles['ChapterTitle']))

            # Parse HTML content
            # We use BeautifulSoup to extract text and basic formatting
            soup = BeautifulSoup(chapter_content, 'html.parser')

            # Simple conversion: Iterate over p tags
            # ReportLab Paragraph supports simple XML-like tags: b, i, u, strike, super, sub
            # We need to sanitize the content to only allow these.

            elements = soup.find_all(['p', 'h1', 'h2', 'h3', 'h4', 'div', 'br', 'img'])

            if not elements:
                # If no structure found, just dump text
                text = soup.get_text()
                # Sanitize text for XML (escape & < >)
                from xml.sax.saxutils import escape
                safe_text = escape(text)
                Story.append(Paragraph(safe_text, styles['Justify']))
                Story.append(Spacer(1, 12))
            else:
                for element in elements:
                    if element.name == 'br':
                        Story.append(Spacer(1, 12))
                        continue

                    if element.name == 'img':
                        src = element.get('src')
                        if src and os.path.exists(src):
                            try:
                                # Scale image if needed
                                im = ReportLabImage(src)
                                # Resize if too wide
                                # A4 width is ~595. Margins 72*2 = 144. Content width ~450.
                                im_width = im.drawWidth
                                im_height = im.drawHeight

                                max_width = 450
                                if im_width > max_width:
                                    ratio = max_width / im_width
                                    im.drawWidth = max_width
                                    im.drawHeight = im_height * ratio

                                Story.append(im)
                                Story.append(Spacer(1, 12))
                            except Exception as e:
                                print(f"Warning: Could not add image {src} to PDF: {e}")
                        continue

                    # Extract text with allowed tags
                    # This is a complex problem. For now, we take .decode_contents() and regex replace disallowed tags?
                    # Or just get_text() and lose formatting?
                    # Better: keep <b> <i> etc.

                    # Convert internal tags to reportlab tags
                    # element.decode_contents() might return <b>Text</b> which is fine.
                    # But <span class="..."> needs to be removed.
                    # Let's try to just clean it.

                    # Very basic cleaner
                    raw_html = str(element)
                    clean_text = self._clean_html_for_pdf(raw_html)

                    if element.name in ['h1', 'h2', 'h3']:
                        style = styles['Heading2']
                    else:
                        style = styles['Justify']

                    try:
                        p = Paragraph(clean_text, style)
                        Story.append(p)
                        Story.append(Spacer(1, 12))
                    except Exception as e:
                        # Fallback if XML parsing fails
                        print(f"Warning: PDF Paragraph error: {e}")
                        safe_text = element.get_text()
                        Story.append(Paragraph(safe_text, style))
                        Story.append(Spacer(1, 12))

            if include_source_links:
                footer_markup = _build_pdf_source_footer(chapter_data.get('url'), story_url)
                if footer_markup:
                    Story.append(Paragraph(footer_markup, styles['SourceFooter']))

            Story.append(PageBreak())

        try:
            doc.build(Story)
            print(f"PDF generated at: {output_path}")
        except Exception as e:
            print(f"Error generating PDF: {e}")
            raise e

    def _clean_html_for_pdf(self, html_str: str) -> str:
        """
        Cleans HTML to be compatible with ReportLab Paragraphs.
        Keeps <b>, <i>, <u>. Removes others.
        """
        # Remove wrapper tag (e.g. <p>...</p>)
        # Regex to match start tag and end tag
        content = re.sub(r'^<[^>]+>', '', html_str)
        content = re.sub(r'</[^>]+>$', '', content)

        # Allowed tags in ReportLab: b, i, u, strike, super, sub, font, br
        # We replace everything else.

        # 1. Unescape entities (ReportLab handles some, but be safe)
        # Actually ReportLab needs XML entities.

        # Strategy: BeautifulSoup get_text() is too aggressive.
        # Let's use regex to remove attributes from tags
        content = re.sub(r'<([a-z][a-z0-9]*)[^>]*>', r'<\1>', content)

        # Replace <strong> with <b>, <em> with <i>
        content = content.replace('<strong>', '<b>').replace('</strong>', '</b>')
        content = content.replace('<em>', '<i>').replace('</em>', '</i>')

        # Remove tags that are not allowed
        allowed = ['b', 'i', 'u', 'strike', 'super', 'sub', 'br']

        def replace_tag(match):
            tag = match.group(1)
            is_close = match.group(0).startswith('</')
            if tag == 'br':
                return '<br/>'
            if tag in allowed:
                return match.group(0)
            return '' # Strip other tags

        content = re.sub(r'</?([a-z]+)[^>]*>', replace_tag, content)

        # Clean up double spaces etc
        content = content.strip()
        return content

    def compile_volume(self, story_id: int, volume_number: int) -> str:
        """
        Compiles a specific volume of a story.
        Respects the story's profile output format.
        """
        # Local import to avoid module-level side effects
        from .database import SessionLocal, Story, Chapter
        from .config import config_manager

        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id,
                Chapter.volume_number == volume_number
            ).order_by(Chapter.index).all()

            if not chapters:
                raise ValueError(f"No chapters found for volume {volume_number} of story {story_id}")

            # Use volume title if available in the first chapter
            volume_title = chapters[0].volume_title
            suffix = volume_title if volume_title else f"Vol {volume_number}"

            return self._compile_chapters(story, chapters, suffix, file_type='volume')

        finally:
            session.close()

    def compile_full_story(self, story_id: int) -> str:
        """
        Compiles the entire story into a single book.
        """
        from .database import SessionLocal, Story, Chapter

        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            chapters = session.query(Chapter).filter(
                Chapter.story_id == story_id
            ).order_by(Chapter.volume_number, Chapter.index).all()

            if not chapters:
                raise ValueError(f"No chapters found for story {story_id}")

            return self._compile_chapters(story, chapters, "Full", file_type='full')

        finally:
            session.close()

    def compile_custom_range(self, story_id: int, chapters: list, file_type: str = 'group') -> str:
        """
        Compiles a custom list of chapters.
        """
        from .database import SessionLocal, Story
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                 raise ValueError(f"Story with ID {story_id} not found")

            # Determine suffix for book title (not filename)
            if file_type == 'single' and len(chapters) == 1:
                suffix = f"{chapters[0].title}"
            elif hasattr(chapters[0], 'index') and hasattr(chapters[-1], 'index'):
                suffix = f"Chapters {chapters[0].index}-{chapters[-1].index}"
            else:
                suffix = "New Chapters"

            return self._compile_chapters(story, chapters, suffix, file_type=file_type)
        finally:
            session.close()

    def compile_filtered(self, story_id: int, chapter_ids: List[int]) -> str:
        """
        Compiles a specific list of chapters by ID.
        """
        from .database import SessionLocal, Story, Chapter
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if not story:
                raise ValueError(f"Story with ID {story_id} not found")

            chapters = session.query(Chapter).filter(
                Chapter.id.in_(chapter_ids)
            ).order_by(Chapter.volume_number, Chapter.index).all()

            if not chapters:
                raise ValueError("No chapters found matching the selection.")

            # Create a descriptive suffix
            suffix = "Custom Selection"
            # If all chapters are from the same volume, mention it?
            # Or if checking specific tags?
            # For now "Custom Selection" is safe.

            return self._compile_chapters(story, chapters, suffix, file_type='chapter_group')
        finally:
            session.close()

    def _compile_chapters(self, story, chapters, suffix: str, file_type: str = 'legacy') -> str:
        """
        Internal method to compile a list of chapters based on story profile.
        """
        # Determine Format
        output_format = 'epub'
        if story.profile:
            output_format = story.profile.output_format.lower()

        # Prepare content
        epub_chapters = []
        epub_images = []

        for chapter in chapters:
            if chapter.local_path and os.path.exists(chapter.local_path):
                try:
                    with open(chapter.local_path, 'r', encoding='utf-8') as f:
                        content = f.read()

                    # Process images
                    soup = BeautifulSoup(content, 'html.parser')
                    images = soup.find_all('img')
                    modified = False

                    if images:
                        for img in images:
                            src = img.get('src')
                            if not src: continue

                            src = urllib.parse.unquote(src)

                            # Resolve absolute path from relative
                            chapter_dir = Path(chapter.local_path).parent
                            try:
                                abs_img_path = (chapter_dir / src).resolve()
                            except Exception:
                                continue

                            if abs_img_path.exists():
                                if str(abs_img_path) not in epub_images:
                                    epub_images.append(str(abs_img_path))

                                if output_format == 'pdf':
                                    img['src'] = str(abs_img_path)
                                    modified = True
                                else:
                                    # EPUB internal path
                                    filename = abs_img_path.name
                                    img['src'] = f"images/{filename}"
                                    modified = True

                    if modified:
                        content = str(soup)

                    chapter_entry = {'title': chapter.title, 'content': content}
                    chapter_url = getattr(chapter, 'source_url', None)
                    if isinstance(chapter_url, str) and chapter_url.strip():
                        chapter_entry['url'] = chapter_url.strip()
                    epub_chapters.append(chapter_entry)
                except Exception as e:
                    print(f"Warning: Could not read chapter {chapter.title}: {e}")
            else:
                print(f"Warning: Chapter {chapter.title} (ID: {chapter.id}) is missing content.")

        if not epub_chapters:
            raise ValueError(f"No content found for {suffix}.")

        book_title = f"{story.title} - {suffix}"

        # Use LibraryManager
        output_path = self.library_manager.get_compiled_absolute_path(story, suffix, ext=output_format, chapters=chapters, file_type=file_type)
        self.library_manager.ensure_directories(output_path.parent)

        # Get profile CSS
        profile_css = None
        if story.profile and story.profile.css:
                profile_css = story.profile.css

        # Source links settings
        raw_story_url = getattr(story, 'source_url', None)
        story_url = raw_story_url.strip() if isinstance(raw_story_url, str) and raw_story_url.strip() else None
        include_source_links = bool(self.library_manager.config.get('include_source_links', True))

        # Dispatch
        if output_format == 'pdf':
            page_size = 'A4'
            if story.profile and story.profile.pdf_page_size:
                page_size = story.profile.pdf_page_size
            self.make_pdf(
                book_title,
                story.author,
                epub_chapters,
                str(output_path),
                story.cover_path,
                css=profile_css,
                page_size=page_size,
                story_url=story_url,
                include_source_links=include_source_links,
            )
        else:
            self.make_epub(
                book_title,
                story.author,
                epub_chapters,
                str(output_path),
                story.cover_path,
                css=profile_css,
                images=epub_images,
                story_url=story_url,
                include_source_links=include_source_links,
            )

        return str(output_path)
