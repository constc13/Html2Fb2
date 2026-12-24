"""HTML → FB2 conversion."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from html import escape as _html_escape
from pathlib import Path
from urllib.parse import SplitResult, parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from lxml import etree

from html2fb2 import __version__

from html2fb2 import settings
from html2fb2.errors import (
    ConversionError,
    CrawlLimitError,
    ExtractionError,
    FetchError,
    OutputError,
    SourceError,
    _CrossHostRedirectError,
)
from html2fb2.fetch import (
    _CrawlSession,
    _display_url,
    _fetch_html_with_final_url,
    _host_allowed,
    _load_source_html,
    _use_client,
    fetch_html,
    is_http_url,
    read_url_file,
)
from html2fb2.model import (
    Article,
    Block,
    Book,
    ChapterLink,
    CodeBlock,
    Emphasis,
    Image,
    Inline,
    InlineCode,
    Link,
    ListBlock,
    ListItem,
    Paragraph,
    SectionHeading,
    Strike,
    Strong,
    Sub,
    Subtitle,
    Sup,
    TableBlock,
    TableCell,
    TableRow,
    Text,
    _INLINE_WRAPPERS,
)
from html2fb2.images import (
    _normalize_image_hosts,
    _process_images,
)
from html2fb2.crawl import (
    ConversionResult,
    _GITHUB_ADAPTER,
    _HABR_ADAPTER,
    _convert_github,
    _convert_habr_crawl,
    _detect_adapter,
    _iter_inline_links,
    _parse_github_repo_url,
)
from html2fb2.markdown import _markdown_to_html
from html2fb2.extract import (
    _ChapterIndex,
    _article_key,
    _book_title_from_chapter_title,
    _chapter_anchor,
    _check_chapter_matches,
    _clean_chapter_blocks,
    _iter_inline_links,
    _missing_parts,
    _parse_habr_article_url,
    _parse_habr_bare_article_id,
    _parse_part_title,
    _raise_part_gap,
    _same_heading_text,
    extract_article,
)
from html2fb2.render import (
    render_book_fb2,
    render_fb2,
)
from html2fb2.text import (
    _clean_published_text,
    _element_raw_text,
    _element_text,
    _inline_plain_text,
    _normalize_author,
    _normalize_space,
    _parse_date_text,
    _russian_date_text,
)

# Facade re-exports used by tests (read-only snapshots; live values live in settings).
FB2_NS = settings.FB2_NS
XLINK_NS = settings.XLINK_NS
NEUTRAL_AUTHOR = settings.NEUTRAL_AUTHOR
TABLE_MAX_SPAN = settings.TABLE_MAX_SPAN
TABLE_MAX_WIDTH = settings.TABLE_MAX_WIDTH
IMAGE_MAX_BYTES = settings.IMAGE_MAX_BYTES
GITHUB_API_MAX_METADATA_BYTES = settings.GITHUB_API_MAX_METADATA_BYTES
HABR_PAGE_HOSTS = settings.HABR_PAGE_HOSTS



# ---------------------------------------------------------------------------
# Source loading




def _build_book(
    source_article: Article,
    *,
    client: httpx.Client | None,
    timeout: float,
    include_images: bool = False,
) -> Book:
    refs = list(source_article.chapters)
    source_ref = _parse_habr_article_url(source_article.source_url)
    source_link: ChapterLink | None = None
    if source_ref is not None:
        for ref in refs:
            if _article_key(ref.blog, ref.article_id) == _article_key(
                source_ref.blog, source_ref.article_id
            ):
                source_link = ref
                break

    if source_link is not None:
        _check_chapter_matches(
            source_article, source_link.part, source_link.title, source_article.source_url
        )
        source_part = source_link.part
        source_title = source_link.title
    else:
        parsed = _parse_part_title(source_article.title)
        if parsed is None:
            raise ExtractionError(
                "Не удалось определить номер части исходной статьи: "
                f"{source_article.title!r}"
            )
        source_part, source_title = parsed
        existing_part = next(
            (ref for ref in refs if ref.part == source_part), None
        )
        if existing_part is not None:
            if source_ref is None and _same_heading_text(
                existing_part.title, source_title
            ):
                # The matching navigation entry may be used to identify the
                # chapter, but the local source page keeps its own src-url.
                source_link = existing_part
                source_ref = _parse_habr_article_url(source_link.url)
                _check_chapter_matches(
                    source_article,
                    source_link.part,
                    source_link.title,
                    source_article.source_url,
                )
            else:
                raise ExtractionError(
                    f"Конфликт списка частей: исходная статья является частью "
                    f"{source_part}, но на неё указывает другая ссылка"
                )
        else:
            source_link = ChapterLink(
                part=source_part,
                title=source_title,
                url=source_article.source_url,
                blog=source_ref.blog if source_ref is not None else "",
                article_id=source_ref.article_id if source_ref is not None else "",
            )
            _check_chapter_matches(
                source_article,
                source_link.part,
                source_link.title,
                source_article.source_url,
            )

    planned_parts = {source_part}
    planned_parts.update(ref.part for ref in refs)
    missing = _missing_parts(planned_parts)
    if missing:
        _raise_part_gap(missing)

    articles_by_part: dict[int, Article] = {source_part: source_article}
    for ref in sorted(refs, key=lambda item: item.part):
        if ref.part in articles_by_part:
            continue
        html, final_url = _fetch_html_with_final_url(
            ref.url, timeout=timeout, client=client
        )
        chapter = extract_article(html, final_url, include_images=include_images)
        _check_chapter_matches(chapter, ref.part, ref.title, ref.url)
        loaded_ref = _parse_habr_article_url(chapter.source_url)
        if loaded_ref is not None and _article_key(
            loaded_ref.blog, loaded_ref.article_id
        ) != _article_key(ref.blog, ref.article_id):
            raise ExtractionError(
                f"Загруженная статья не совпадает со ссылкой на часть "
                f"{ref.part}: {_display_url(ref.url)}"
            )
        articles_by_part[ref.part] = chapter

    parts = sorted(articles_by_part)

    # part -> (blog, article_id) of the chapter that is actually included.
    # Navigation links are localized only when they address one of these
    # exact articles; anything else stays an external link.
    chapter_keys: dict[int, tuple[str, str]] = {}
    for ref in refs:
        chapter_keys[ref.part] = _article_key(ref.blog, ref.article_id)
    if source_link is not None and source_link.part not in chapter_keys:
        chapter_keys[source_link.part] = _article_key(
            source_link.blog, source_link.article_id
        )
    source_key = chapter_keys.get(source_part)
    if source_key is None or not source_key[0] or not source_key[1]:
        # A local source without its own URL in the navigation has no article
        # id. Infer it from an unambiguous part/title match in the loaded
        # chapters, for internal anchors only: src-url stays the local one.
        inferred: set[tuple[str, str]] = set()
        for chapter in articles_by_part.values():
            for link in chapter.chapters:
                if link.part == source_part and _same_heading_text(
                    link.title, source_title
                ):
                    inferred.add(_article_key(link.blog, link.article_id))
        if len(inferred) == 1:
            chapter_keys[source_part] = next(iter(inferred))
    chapters: list[Article] = []
    chapter_index = _ChapterIndex(
        by_part=dict(chapter_keys),
        article_keys=frozenset(chapter_keys.values()),
    )
    for part in parts:
        chapter = articles_by_part[part]
        cleaned_blocks = _clean_chapter_blocks(
            chapter.blocks,
            part=part,
            chapter_index=chapter_index,
        )
        chapters.append(replace(chapter, blocks=cleaned_blocks))

    first = chapters[0]
    authors: list[str] = []
    for chapter in chapters:
        author = chapter.author.strip()
        if author and author not in authors:
            authors.append(author)
    if not authors:
        authors.append(settings.NEUTRAL_AUTHOR)

    # A remote source points to the first canonical page; a local file keeps
    # its own src-url even when the book starts from another part.
    source_url = (
        first.source_url
        if is_http_url(source_article.source_url)
        else source_article.source_url
    )
    return Book(
        title=_book_title_from_chapter_title(first.title),
        authors=authors,
        lang=first.lang or settings.DEFAULT_LANG,
        genre=first.genre or settings.DEFAULT_GENRE,
        source_url=source_url,
        chapters=chapters,
    )


# ---------------------------------------------------------------------------
# Output paths and top-level API


_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


def _sanitize_filename(name: str) -> str:
    name = _INVALID_FILENAME_RE.sub("_", name).strip(" .")
    name = re.sub(r" {2,}", " ", name)
    if not name:
        return "article"
    if name.upper() in _RESERVED_WINDOWS_NAMES:
        name += "_"
    return name[:120]


def default_output_filename(source: str | Path) -> str:
    """Choose a readable .fb2 file name from a .url path or a URL."""
    source_text = str(source).strip()
    if "://" in source_text:
        if is_http_url(source_text):
            parts = urlsplit(source_text)
            path = unquote(parts.path).rstrip("/")
            segment = path.rsplit("/", 1)[-1] if path else ""
            segment = re.sub(
                r"\.(?:html?|php|aspx?|jsp)$", "", segment, flags=re.IGNORECASE
            )
            name = segment or parts.hostname or "article"
        else:
            name = "article"
    else:
        name = Path(source_text).stem or "article"
    return _sanitize_filename(name) + ".fb2"


def resolve_output_path(
    source: str | Path,
    output: str | Path | None = None,
    *,
    out_dir: str | Path = "Out",
) -> Path:
    """Resolve the FB2 output path for a source and optional -o value."""
    default_name = default_output_filename(source)
    if output is None:
        return Path(out_dir) / default_name
    raw_output = str(output)
    output_path = Path(output)
    if raw_output.endswith(("/", "\\")) or (output_path.exists() and output_path.is_dir()):
        return output_path / default_name
    return output_path


def _remote_url_from_source(source: str) -> str | None:
    raw = source.strip()
    if not raw:
        return None
    if "://" in raw and not re.match(r"^[A-Za-z]:[\\/]", raw):
        if is_http_url(raw):
            return raw
        return None
    path = Path(raw)
    if path.exists() and path.is_file() and path.suffix.lower() == ".url":
        return read_url_file(path)
    return None


def convert_source(
    source: str | Path,
    *,
    client: httpx.Client | None = None,
    timeout: float = settings.DEFAULT_TIMEOUT,
    crawl: bool = False,
    images: bool = False,
    image_hosts: Sequence[str] | None = None,
    warnings: list[str] | None = None,
) -> ConversionResult:
    """Convert *source* and return FB2 XML together with warnings."""
    if warnings is None:
        warnings = []
    extra_image_hosts = _normalize_image_hosts(image_hosts)
    source_text = str(source).strip()
    url = _remote_url_from_source(source_text)
    adapter = _detect_adapter(url)
    if adapter is _GITHUB_ADAPTER:
        assert url is not None
        repo = _parse_github_repo_url(url)
        assert repo is not None
        return _convert_github(
            repo,
            source_url=url,
            crawl=crawl,
            images=images,
            client=client,
            timeout=timeout,
            warnings=warnings,
            extra_image_hosts=extra_image_hosts,
        )
    if adapter is _HABR_ADAPTER and crawl and url is not None:
        return _convert_habr_crawl(
            url,
            images=images,
            client=client,
            timeout=timeout,
            warnings=warnings,
            extra_image_hosts=extra_image_hosts,
        )

    html, source_url = _load_source_html(
        source_text, timeout=timeout, client=client
    )
    article = extract_article(html, source_url, include_images=images)
    if crawl and _parse_habr_article_url(article.source_url) is not None:
        return _convert_habr_crawl(
            article.source_url,
            images=images,
            client=client,
            timeout=timeout,
            warnings=warnings,
            preloaded_article=article,
            extra_image_hosts=extra_image_hosts,
        )
    if crawl:
        warnings.append(
            f"--crawl неприменим к источнику {_display_url(source_text)}: "
            "обход требует HTTP(S)-страницы Habr или корня GitHub; "
            "возвращена одиночная статья"
        )
    if article.chapters and not crawl:
        book = _build_book(
            article,
            client=client,
            timeout=timeout,
            include_images=images,
        )
        if images:
            _process_images(
                book.chapters,
                client=client,
                timeout=timeout,
                warnings=warnings,
                extra_image_hosts=extra_image_hosts,
            )
        return ConversionResult(render_book_fb2(book), warnings)
    if images:
        _process_images(
            [article],
            client=client,
            timeout=timeout,
            warnings=warnings,
            extra_image_hosts=extra_image_hosts,
        )
    return ConversionResult(render_fb2(article), warnings)


def html_to_fb2(
    source: str | Path,
    *,
    client: httpx.Client | None = None,
    timeout: float = settings.DEFAULT_TIMEOUT,
    crawl: bool = False,
    images: bool = False,
    image_hosts: Sequence[str] | None = None,
) -> str:
    """Convert a page at *source* (.url path, URL, or local HTML) into FB2 XML.

    A Habr page that links a confirmed multi-part series is assembled into a
    single book; otherwise the page is rendered as one article. ``crawl``
    enables the bounded related-material crawl for Habr and the GitHub README
    adapter; ``images`` opts in to embedding extracted images.
    """
    return convert_source(
        source,
        client=client,
        timeout=timeout,
        crawl=crawl,
        images=images,
        image_hosts=image_hosts,
    ).xml


def save_fb2(
    source: str | Path,
    output: str | Path | None = None,
    *,
    client: httpx.Client | None = None,
    timeout: float = settings.DEFAULT_TIMEOUT,
    out_dir: str | Path = "Out",
    crawl: bool = False,
    images: bool = False,
    image_hosts: Sequence[str] | None = None,
    warnings: list[str] | None = None,
) -> Path:
    """Convert *source*, atomically save the FB2 file, and return its path."""
    source_text = str(source).strip()
    output_path = resolve_output_path(source_text, output, out_dir=out_dir)
    result = convert_source(
        source_text,
        client=client,
        timeout=timeout,
        crawl=crawl,
        images=images,
        image_hosts=image_hosts,
        warnings=warnings,
    )
    xml = result.xml
    temp_path: Path | None = None
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            dir=str(output_path.parent),
        )
        temp_path = Path(temp_name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(xml)
            if not xml.endswith("\n"):
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, output_path)
        temp_path = None
    except OSError as exc:
        raise OutputError(f"Не удалось сохранить FB2 в {output_path}: {exc}") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return output_path
