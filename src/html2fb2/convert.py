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
# FB2 rendering


def _qn(tag: str) -> str:
    return f"{{{settings.FB2_NS}}}{tag}"


def _normalize_image_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    netloc = host
    if parts.port is not None and not (
        (scheme == "http" and parts.port == 80)
        or (scheme == "https" and parts.port == 443)
    ):
        netloc = f"{host}:{parts.port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def _image_binary_id(image: Image) -> str:
    normalized = _normalize_image_url(image.src)
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]
    return f"img-{digest}"


def _iter_inline_images(inlines: Sequence[Inline]) -> Iterator[Image]:
    for node in inlines:
        if isinstance(node, Image):
            yield node
        elif isinstance(node, _INLINE_WRAPPERS):
            yield from _iter_inline_images(node.children)


def _iter_block_images(blocks: Sequence[Block]) -> Iterator[Image]:
    for block in blocks:
        if isinstance(block, Image):
            yield block
        elif isinstance(block, Paragraph):
            yield from _iter_inline_images(block.inlines)
        elif isinstance(block, Subtitle):
            yield from _iter_inline_images(block.inlines)
        elif isinstance(block, ListBlock):
            for item in block.items:
                yield from _iter_inline_images(item.inlines)
                for child in item.children:
                    yield from _iter_block_images([child])
        elif isinstance(block, TableBlock):
            for row in block.rows:
                for cell in row.cells:
                    yield from _iter_inline_images(cell.inlines)


def _collect_binaries(blocks_list: Sequence[Sequence[Block]]) -> dict[str, tuple[str, bytes]]:
    binaries: dict[str, tuple[str, bytes]] = {}
    for blocks in blocks_list:
        for image in _iter_block_images(blocks):
            if image.data is None or not image.content_type:
                continue
            binary_id = _image_binary_id(image)
            if binary_id not in binaries:
                binaries[binary_id] = (image.content_type, image.data)
    return binaries


def _append_binaries(
    root: etree._Element, binaries: dict[str, tuple[str, bytes]]
) -> None:
    for binary_id, (content_type, data) in binaries.items():
        binary = etree.SubElement(root, _qn("binary"))
        binary.set("id", binary_id)
        binary.set("content-type", content_type)
        binary.text = base64.b64encode(data).decode("ascii")


def _append_text_node(parent: etree._Element, text: str) -> None:
    if not text:
        return
    if len(parent) == 0:
        parent.text = (parent.text or "") + text
    else:
        last = parent[-1]
        last.tail = (last.tail or "") + text


def _append_inlines(
    parent: etree._Element,
    inlines: list[Inline],
    *,
    initial_text: str = "",
) -> None:
    if initial_text:
        _append_text_node(parent, initial_text)
    for node in inlines:
        if isinstance(node, Text):
            _append_text_node(parent, node.text)
        elif isinstance(node, Image):
            if node.data is not None and node.content_type:
                image = etree.SubElement(parent, _qn("image"))
                image.set(f"{{{settings.XLINK_NS}}}href", f"#{_image_binary_id(node)}")
                if node.alt:
                    image.set("alt", node.alt)
            elif node.alt or node.caption:
                _append_text_node(parent, node.alt or node.caption)
        elif isinstance(node, Strong):
            child = etree.SubElement(parent, _qn("strong"))
            _append_inlines(child, node.children)
        elif isinstance(node, Emphasis):
            child = etree.SubElement(parent, _qn("emphasis"))
            _append_inlines(child, node.children)
        elif isinstance(node, Strike):
            child = etree.SubElement(parent, _qn("strikethrough"))
            _append_inlines(child, node.children)
        elif isinstance(node, InlineCode):
            child = etree.SubElement(parent, _qn("code"))
            _append_inlines(child, node.children)
        elif isinstance(node, Sub):
            child = etree.SubElement(parent, _qn("sub"))
            _append_inlines(child, node.children)
        elif isinstance(node, Sup):
            child = etree.SubElement(parent, _qn("sup"))
            _append_inlines(child, node.children)
        elif isinstance(node, Link):
            link = etree.SubElement(parent, _qn("a"))
            link.set(f"{{{settings.XLINK_NS}}}href", node.href)
            _append_inlines(link, node.children)


def _add_author(parent: etree._Element, author: str) -> None:
    parts = author.split()
    author_element = etree.SubElement(parent, _qn("author"))
    if len(parts) >= 2:
        etree.SubElement(author_element, _qn("first-name")).text = parts[0]
        if len(parts) > 2:
            etree.SubElement(author_element, _qn("middle-name")).text = " ".join(parts[1:-1])
        etree.SubElement(author_element, _qn("last-name")).text = parts[-1]
    else:
        etree.SubElement(author_element, _qn("nickname")).text = parts[0] if parts else settings.NEUTRAL_AUTHOR


def _split_sections(blocks: list[Block]) -> list[tuple[str | None, list[Block]]]:
    sections: list[tuple[str | None, list[Block]]] = []
    title: str | None = None
    content: list[Block] = []
    for block in blocks:
        if isinstance(block, SectionHeading):
            if content:
                sections.append((title, content))
            title = block.text
            content = []
        else:
            content.append(block)
    if content:
        sections.append((title, content))
    return sections


def _render_list(parent: etree._Element, block: ListBlock, depth: int) -> None:
    for index, item in enumerate(block.items):
        paragraph = etree.SubElement(parent, _qn("p"))
        if block.ordered:
            marker = f"{block.start + index}. "
        else:
            marker = "• "
        prefix = "  " * depth + marker
        _append_inlines(paragraph, item.inlines, initial_text=prefix)
        for child in item.children:
            _render_list(parent, child, depth + 1)




def _text_width(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


_TABLE_PAD_CHAR = "\u00b7"


def _pad_text(text: str, width: int) -> str:
    padding = max(0, width - _text_width(text))
    return text + _TABLE_PAD_CHAR * padding


_TABLE_SEPARATOR = " | "
_TABLE_SEP_WIDTH = len(_TABLE_SEPARATOR)


def _take_width_prefix(word: str, width: int) -> tuple[str, str]:
    prefix = ""
    for index, char in enumerate(word):
        if prefix and _text_width(prefix + char) > width:
            return prefix, word[index:]
        prefix += char
    return prefix, ""


def _wrap_text(text: str, width: int) -> list[str]:
    word_text = _normalize_space(text)
    if not word_text:
        return [""]
    width = max(1, width)
    lines: list[str] = []
    current = ""
    for original_word in word_text.split():
        pending = original_word
        while _text_width(pending) > width:
            chunk, pending = _take_width_prefix(pending, width)
            if current:
                lines.append(current)
                current = ""
            lines.append(chunk)
        if not pending:
            continue
        if not current:
            current = pending
        elif _text_width(current + " " + pending) <= width:
            current = current + " " + pending
        else:
            lines.append(current)
            current = pending
    if current:
        lines.append(current)
    return lines or [""]


def _table_lines(block: TableBlock) -> list[str]:
    # Lay cells on a grid so rowspan/colspan keep the text columns aligned.
    cells_by_position: dict[tuple[int, int], TableCell] = {}
    occupied: set[tuple[int, int]] = set()
    max_row = -1
    column_count = 0

    for row_index, row in enumerate(block.rows):
        max_row = max(max_row, row_index)
        col = 0
        for cell in row.cells:
            while (row_index, col) in occupied:
                col += 1
            cells_by_position[(row_index, col)] = cell
            for row_offset in range(cell.rowspan):
                target_row = row_index + row_offset
                max_row = max(max_row, target_row)
                for col_offset in range(cell.colspan):
                    target_col = col + col_offset
                    column_count = max(column_count, target_col + 1)
                    if row_offset == 0 and col_offset == 0:
                        continue
                    occupied.add((target_row, target_col))
            col += cell.colspan
            column_count = max(column_count, col)

    if column_count == 0:
        return []

    cell_texts = {
        position: _inline_plain_text(cell.inlines)
        for position, cell in cells_by_position.items()
    }
    natural = [1] * column_count
    minimum = [1] * column_count
    for (row_index, col), cell in cells_by_position.items():
        if cell.colspan != 1:
            continue
        text = cell_texts[(row_index, col)]
        natural[col] = max(natural[col], _text_width(text))
        minimum[col] = max(
            minimum[col],
            max((_text_width(word) for word in text.split()), default=1),
        )

    separator_width = _TABLE_SEP_WIDTH * (column_count - 1)
    available = max(column_count, settings.TABLE_MAX_WIDTH - separator_width)
    if sum(natural) <= available:
        widths = natural[:]
    else:
        widths = minimum[:]
        while sum(widths) > available:
            widest = max(range(column_count), key=lambda index: widths[index])
            if widths[widest] <= 1:
                break
            widths[widest] -= 1
        remaining = max(0, available - sum(widths))
        while remaining:
            candidates = [
                index
                for index in range(column_count)
                if widths[index] < natural[index]
            ]
            if not candidates:
                break
            chosen = max(
                candidates,
                key=lambda index: (natural[index] - widths[index], -index),
            )
            widths[chosen] += 1
            remaining -= 1

    # Make sure a spanning header/content fits into its columns.
    for (row_index, col), cell in cells_by_position.items():
        if cell.colspan <= 1:
            continue
        span = min(cell.colspan, column_count - col)
        span_width = sum(widths[col : col + span]) + _TABLE_SEP_WIDTH * (span - 1)
        deficit = _text_width(cell_texts[(row_index, col)]) - span_width
        if deficit > 0:
            extra, remainder = divmod(deficit, span)
            for offset in range(span):
                widths[col + offset] += extra
            for offset in range(remainder):
                widths[col + offset] += 1

    lines: list[str] = []
    for row_index in range(max_row + 1):
        segments: list[tuple[list[str], int]] = []
        col = 0
        while col < column_count:
            cell = cells_by_position.get((row_index, col))
            if cell is None:
                segments.append(([""], widths[col]))
                col += 1
                continue
            span = min(cell.colspan, column_count - col)
            span_width = sum(widths[col : col + span]) + _TABLE_SEP_WIDTH * (span - 1)
            segments.append(
                (_wrap_text(cell_texts[(row_index, col)], span_width), span_width)
            )
            col += span

        row_height = max(len(cell_lines) for cell_lines, _ in segments)
        for line_index in range(row_height):
            parts: list[str] = []
            for index, (cell_lines, segment_width) in enumerate(segments):
                text = cell_lines[line_index] if line_index < len(cell_lines) else ""
                # Keep the last column unpadded so no trailing filler appears.
                parts.append(
                    _pad_text(text, segment_width)
                    if index < len(segments) - 1
                    else text
                )
            lines.append(_TABLE_SEPARATOR.join(parts).rstrip())
        if row_index == 0 and any(
            cells_by_position[(row_index, col)].header
            for col in range(column_count)
            if (row_index, col) in cells_by_position
        ):
            lines.append("-+-".join("-" * width for width in widths))

    return lines


def _render_image_block(parent: etree._Element, image: Image) -> None:
    if image.data is not None and image.content_type:
        paragraph = etree.SubElement(parent, _qn("p"))
        element = etree.SubElement(paragraph, _qn("image"))
        element.set(f"{{{settings.XLINK_NS}}}href", f"#{_image_binary_id(image)}")
        if image.alt:
            element.set("alt", image.alt)
        if image.caption:
            etree.SubElement(parent, _qn("p")).text = image.caption
        return
    fallback = image.alt or image.caption
    if fallback:
        etree.SubElement(parent, _qn("p")).text = fallback
    if image.caption and image.caption != image.alt:
        etree.SubElement(parent, _qn("p")).text = image.caption


def _render_block(parent: etree._Element, block: Block) -> None:
    if isinstance(block, Image):
        _render_image_block(parent, block)
    elif isinstance(block, Paragraph):
        if len(block.inlines) == 1 and isinstance(block.inlines[0], Image):
            _render_image_block(parent, block.inlines[0])
            return
        paragraph = etree.SubElement(parent, _qn("p"))
        _append_inlines(paragraph, block.inlines)
    elif isinstance(block, Subtitle):
        subtitle = etree.SubElement(parent, _qn("subtitle"))
        _append_inlines(subtitle, block.inlines)
    elif isinstance(block, CodeBlock):
        paragraph = etree.SubElement(parent, _qn("p"))
        code = etree.SubElement(paragraph, _qn("code"))
        code.text = block.text
    elif isinstance(block, ListBlock):
        _render_list(parent, block, 0)
    elif isinstance(block, TableBlock):
        for line in _table_lines(block):
            paragraph = etree.SubElement(parent, _qn("p"))
            code = etree.SubElement(paragraph, _qn("code"))
            code.text = line


_INDENT_ELEMENTS = {
    "FictionBook",
    "description",
    "title-info",
    "document-info",
    "author",
    "body",
    "section",
    "title",
    "annotation",
}


def _indent_structural(element: etree._Element, level: int = 0) -> None:
    if not isinstance(element.tag, str):
        return
    local_name = etree.QName(element).localname
    if local_name not in _INDENT_ELEMENTS:
        return
    children = list(element)
    if not children:
        return
    element.text = "\n" + "  " * (level + 1)
    for index, child in enumerate(children):
        _indent_structural(child, level + 1)
        child.tail = "\n" + "  " * (level + 1 if index < len(children) - 1 else level)


def _document_id(source_url: str, title: str) -> str:
    digest = hashlib.sha1(f"{source_url}|{title}".encode("utf-8")).hexdigest()
    return f"html2fb2-{digest[:16]}"


def _add_document_info(
    description: etree._Element,
    *,
    source_url: str,
    title: str,
    document_date: date | None,
) -> None:
    source_url = _display_url(source_url)
    document_info = etree.SubElement(description, _qn("document-info"))
    doc_author = etree.SubElement(document_info, _qn("author"))
    etree.SubElement(doc_author, _qn("nickname")).text = "html2fb2"
    etree.SubElement(document_info, _qn("program-used")).text = f"html2fb2 {__version__}"
    created_date = document_date or date.today()
    doc_date = etree.SubElement(document_info, _qn("date"))
    doc_date.set("value", created_date.isoformat())
    doc_date.text = created_date.isoformat()
    etree.SubElement(document_info, _qn("src-url")).text = source_url
    etree.SubElement(document_info, _qn("id")).text = _document_id(source_url, title)
    etree.SubElement(document_info, _qn("version")).text = "1.0"


def _serialize_fb2(root: etree._Element) -> str:
    _indent_structural(root, 0)
    data = etree.tostring(
        root, encoding="utf-8", xml_declaration=True, pretty_print=False
    )
    data = data.replace(
        b"<?xml version='1.0' encoding='utf-8'?>",
        b'<?xml version="1.0" encoding="utf-8"?>',
        1,
    )
    if not data.endswith(b"\n"):
        data += b"\n"
    return data.decode("utf-8")


def render_fb2(article: Article, *, document_date: date | None = None) -> str:
    """Render an extracted article as an FB2 2.1 XML string."""
    if not article.title.strip():
        raise ConversionError("Нельзя сформировать FB2 без названия статьи")
    sections = _split_sections(article.blocks)
    if not sections:
        raise ConversionError("В статье нет содержимого для FB2")

    root = etree.Element(_qn("FictionBook"), nsmap={None: settings.FB2_NS, "xlink": settings.XLINK_NS})

    description = etree.SubElement(root, _qn("description"))
    title_info = etree.SubElement(description, _qn("title-info"))
    etree.SubElement(title_info, _qn("genre")).text = article.genre or settings.DEFAULT_GENRE
    _add_author(title_info, article.author.strip() or settings.NEUTRAL_AUTHOR)
    etree.SubElement(title_info, _qn("book-title")).text = article.title
    if article.annotation:
        annotation = etree.SubElement(title_info, _qn("annotation"))
        etree.SubElement(annotation, _qn("p")).text = article.annotation
    if article.published is not None:
        title_date = etree.SubElement(title_info, _qn("date"))
        title_date.set("value", article.published.isoformat())
        title_date.text = article.published_text or _russian_date_text(article.published)
    etree.SubElement(title_info, _qn("lang")).text = article.lang or settings.DEFAULT_LANG

    _add_document_info(
        description,
        source_url=article.source_url,
        title=article.title,
        document_date=document_date,
    )

    body = etree.SubElement(root, _qn("body"))
    body_title = etree.SubElement(body, _qn("title"))
    etree.SubElement(body_title, _qn("p")).text = article.title
    for section_title, blocks in sections:
        section = etree.SubElement(body, _qn("section"))
        if section_title is not None:
            title_element = etree.SubElement(section, _qn("title"))
            etree.SubElement(title_element, _qn("p")).text = section_title
        for block in blocks:
            _render_block(section, block)
    _append_binaries(root, _collect_binaries([article.blocks]))

    return _serialize_fb2(root)


def render_book_fb2(book: Book, *, document_date: date | None = None) -> str:
    """Render an extracted multi-part book as an FB2 2.1 XML string."""
    if not book.title.strip():
        raise ConversionError("Нельзя сформировать FB2 без названия книги")
    if not book.chapters:
        raise ConversionError("В книге нет частей для FB2")

    root = etree.Element(_qn("FictionBook"), nsmap={None: settings.FB2_NS, "xlink": settings.XLINK_NS})

    description = etree.SubElement(root, _qn("description"))
    title_info = etree.SubElement(description, _qn("title-info"))
    etree.SubElement(title_info, _qn("genre")).text = book.genre or settings.DEFAULT_GENRE
    authors = [author.strip() for author in book.authors if author.strip()]
    if not authors:
        authors = [settings.NEUTRAL_AUTHOR]
    for author in authors:
        author_element = etree.SubElement(title_info, _qn("author"))
        etree.SubElement(author_element, _qn("nickname")).text = author
    etree.SubElement(title_info, _qn("book-title")).text = book.title
    etree.SubElement(title_info, _qn("lang")).text = book.lang or settings.DEFAULT_LANG

    _add_document_info(
        description,
        source_url=book.source_url,
        title=book.title,
        document_date=document_date,
    )

    body = etree.SubElement(root, _qn("body"))
    body_title = etree.SubElement(body, _qn("title"))
    etree.SubElement(body_title, _qn("p")).text = book.title
    for part, chapter in enumerate(book.chapters, 1):
        section = etree.SubElement(body, _qn("section"))
        section.set("id", _chapter_anchor(part))
        chapter_title = etree.SubElement(section, _qn("title"))
        etree.SubElement(chapter_title, _qn("p")).text = chapter.title

        intro_blocks: list[Block] = []
        heading_groups: list[tuple[str, list[Block]]] = []
        for block in chapter.blocks:
            if isinstance(block, SectionHeading):
                heading_groups.append((block.text, []))
            elif heading_groups:
                heading_groups[-1][1].append(block)
            else:
                intro_blocks.append(block)

        date_text = ""
        if chapter.published is not None:
            date_text = chapter.published_text or _russian_date_text(chapter.published)

        if not heading_groups:
            if date_text:
                etree.SubElement(section, _qn("p")).text = date_text
            for block in chapter.blocks:
                _render_block(section, block)
            continue

        if intro_blocks or date_text:
            intro_section = etree.SubElement(section, _qn("section"))
            if date_text:
                etree.SubElement(intro_section, _qn("p")).text = date_text
            for block in intro_blocks:
                _render_block(intro_section, block)
        for heading, blocks in heading_groups:
            nested_section = etree.SubElement(section, _qn("section"))
            nested_title = etree.SubElement(nested_section, _qn("title"))
            etree.SubElement(nested_title, _qn("p")).text = heading
            for block in blocks:
                _render_block(nested_section, block)
            if not blocks:
                etree.SubElement(nested_section, _qn("p"))
    _append_binaries(
        root, _collect_binaries([chapter.blocks for chapter in book.chapters])
    )

    return _serialize_fb2(root)


# ---------------------------------------------------------------------------
# Source adapters, GitHub README and bounded crawling


@dataclass(frozen=True, slots=True)
class ConversionResult:
    xml: str
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class _SourceAdapter:
    name: str
    matches: Callable[[str | None], bool]


@dataclass(frozen=True, slots=True)
class _GitHubRepo:
    owner: str
    repo: str

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True, slots=True)
class _GitHubDoc:
    repo: _GitHubRepo
    ref: str
    path: str

    @property
    def blob_url(self) -> str:
        encoded = quote(self.path, safe="/")
        return f"{self.repo.url}/blob/{self.ref}/{encoded}"

    @property
    def raw_url(self) -> str:
        encoded = quote(self.path, safe="/")
        return (
            f"https://raw.githubusercontent.com/{self.repo.owner}/"
            f"{self.repo.repo}/{self.ref}/{encoded}"
        )


def _parse_github_repo_url(url: str) -> _GitHubRepo | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
        return None
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo or owner in (".", "..") or repo in (".", ".."):
        return None
    return _GitHubRepo(owner=owner, repo=repo)


def _is_github_source(url: str | None) -> bool:
    return url is not None and _parse_github_repo_url(url) is not None


def _is_habr_source(url: str | None) -> bool:
    if url is None:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.hostname or "").lower() in ("habr.com", "www.habr.com")


_GITHUB_ADAPTER = _SourceAdapter("github", _is_github_source)
_HABR_ADAPTER = _SourceAdapter("habr", _is_habr_source)
_GENERIC_ADAPTER = _SourceAdapter("generic", lambda _url: True)


def _detect_adapter(url: str | None) -> _SourceAdapter:
    if _GITHUB_ADAPTER.matches(url):
        return _GITHUB_ADAPTER
    if _HABR_ADAPTER.matches(url):
        return _HABR_ADAPTER
    return _GENERIC_ADAPTER






def _resolve_repo_relative(path: str) -> str | None:
    if "\\" in path:
        path = path.replace("\\", "/")
    if path.startswith("/"):
        joined = path.lstrip("/")
    else:
        joined = path
    if not joined:
        return ""
    normalized = posixpath.normpath(joined)
    if normalized == ".":
        return ""
    if (
        normalized == ".."
        or normalized.startswith("../")
        or normalized.startswith("/")
    ):
        return None
    return normalized


def _resolve_markdown_href(
    kind: str,
    href: str,
    *,
    doc: _GitHubDoc,
    warnings: list[str],
) -> str | None:
    value = href.strip()
    if not value or value.startswith("#"):
        return None
    lower = value.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:")):
        return None
    if lower.startswith("mailto:"):
        return value if kind == "link" else None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme:
        if parts.scheme.lower() in ("http", "https") and parts.netloc:
            return value
        return None
    if parts.netloc:
        return None
    raw_path = unquote(parts.path)
    base = "" if raw_path.startswith("/") else posixpath.dirname(doc.path)
    candidate = raw_path.lstrip("/") if raw_path.startswith("/") else (
        posixpath.join(base, raw_path) if base else raw_path
    )
    normalized = _resolve_repo_relative(candidate)
    if normalized is None:
        warnings.append(
            f"Пропущена ссылка за пределы репозитория: {value}"
        )
        return None
    suffix = ""
    if parts.query:
        suffix += f"?{parts.query}"
    if parts.fragment:
        suffix += f"#{parts.fragment}"
    encoded = quote(normalized, safe="/")
    if kind == "image":
        if not normalized:
            return None
        return (
            f"https://raw.githubusercontent.com/{doc.repo.owner}/{doc.repo.repo}/"
            f"{doc.ref}/{encoded}{suffix}"
        )
    if not normalized and not raw_path:
        return f"{doc.repo.url}{suffix}"
    if raw_path.endswith("/") or not normalized:
        tree = f"{doc.repo.url}/tree/{doc.ref}"
        if encoded:
            tree += f"/{encoded}"
        return f"{tree}{suffix}"
    return f"{doc.repo.url}/blob/{doc.ref}/{encoded}{suffix}"


def _parse_github_doc_link(
    href: str, repo: _GitHubRepo, ref: str
) -> str | None:
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    ref_parts = ref.split("/")
    path = ""
    if host in ("github.com", "www.github.com"):
        path_start = 3 + len(ref_parts)
        if len(segments) <= path_start or segments[2].lower() != "blob":
            return None
        if (
            segments[0].casefold() != repo.owner.casefold()
            or segments[1].casefold() != repo.repo.casefold()
            or segments[3:path_start] != ref_parts
        ):
            return None
        path = "/".join(segments[path_start:])
    elif host == "raw.githubusercontent.com":
        path_start = 2 + len(ref_parts)
        if len(segments) <= path_start:
            return None
        if (
            segments[0].casefold() != repo.owner.casefold()
            or segments[1].casefold() != repo.repo.casefold()
            or segments[2:path_start] != ref_parts
        ):
            return None
        path = "/".join(segments[path_start:])
    else:
        return None
    normalized = _resolve_repo_relative(path)
    if not normalized:
        return None
    if not normalized.lower().endswith((".md", ".markdown")):
        return None
    return normalized


def _iter_inline_links(nodes: Sequence[Inline]) -> Iterator[Link]:
    for node in nodes:
        if isinstance(node, Link):
            yield node
            yield from _iter_inline_links(node.children)
        elif isinstance(node, _INLINE_WRAPPERS):
            yield from _iter_inline_links(node.children)


def _iter_block_links(blocks: Sequence[Block]) -> Iterator[Link]:
    for block in blocks:
        if isinstance(block, Paragraph):
            yield from _iter_inline_links(block.inlines)
        elif isinstance(block, Subtitle):
            yield from _iter_inline_links(block.inlines)
        elif isinstance(block, ListBlock):
            for item in block.items:
                yield from _iter_inline_links(item.inlines)
                for child in item.children:
                    yield from _iter_block_links([child])
        elif isinstance(block, TableBlock):
            for row in block.rows:
                for cell in row.cells:
                    yield from _iter_inline_links(cell.inlines)


def _github_article(
    doc: _GitHubDoc,
    markdown: str,
    *,
    source_url: str,
    include_images: bool,
    warnings: list[str],
) -> Article:
    fallback_title = doc.repo.slug if doc.path.lower() == "readme.md" else (
        posixpath.splitext(posixpath.basename(doc.path))[0] or doc.path
    )

    def resolver(kind: str, href: str) -> str | None:
        return _resolve_markdown_href(kind, href, doc=doc, warnings=warnings)

    html, _title = _markdown_to_html(
        markdown,
        fallback_title=fallback_title,
        author=doc.repo.owner,
        resolver=resolver,
    )
    return extract_article(html, source_url, include_images=include_images)


def _parse_github_readme_download_url(
    download_url: str, repo: _GitHubRepo
) -> tuple[str, str] | None:
    try:
        parts = urlsplit(download_url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() != "raw.githubusercontent.com":
        return None
    segments = [
        unquote(segment) for segment in parts.path.split("/") if segment
    ]
    if len(segments) < 4:
        return None
    owner, repo_name, ref = segments[0], segments[1], segments[2]
    if (
        owner.casefold() != repo.owner.casefold()
        or repo_name.casefold() != repo.repo.casefold()
        or not ref
    ):
        return None
    path = _resolve_repo_relative("/".join(segments[3:]))
    if not path:
        return None
    return ref, path


def _github_api_ref(metadata: dict[str, object]) -> str | None:
    candidates: list[object] = [metadata.get("url")]
    links = metadata.get("_links")
    if isinstance(links, dict):
        self_link = links.get("self")
        if isinstance(self_link, dict):
            candidates.append(self_link.get("href"))
        else:
            candidates.append(self_link)
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            parts = urlsplit(candidate)
        except ValueError:
            continue
        values = parse_qs(parts.query).get("ref")
        if values and values[0]:
            return values[0]
    return None


def _validate_github_api_path(value: object) -> str | None:
    if not isinstance(value, str) or not value or value.startswith("/"):
        return None
    if "\\" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if posixpath.normpath(value) != value:
        return None
    return value


def _discover_github_readme(
    session: _CrawlSession, repo: _GitHubRepo
) -> tuple[str, str, str]:
    accept = "text/markdown,text/plain;q=0.9,*/*;q=0.5"
    # Fast path keeps the common case at one or two raw requests.
    for ref in ("main", "master"):
        doc = _GitHubDoc(repo=repo, ref=ref, path="README.md")
        result = session.fetch_text(
            doc.raw_url,
            accept=accept,
            optional=True,
            allowed_hosts=settings.GITHUB_PAGE_HOSTS,
        )
        if result is not None:
            return ref, "README.md", result[0]
    absence = f"Не удалось найти README.md в репозитории {repo.slug}"
    api_url = f"https://api.github.com/repos/{repo.owner}/{repo.repo}/readme"
    try:
        metadata_raw, _ = session.fetch_bytes(
            api_url,
            accept="application/vnd.github+json",
            allowed_hosts=settings.GITHUB_API_HOSTS,
            max_bytes=settings.GITHUB_API_MAX_METADATA_BYTES,
        )
    except _CrossHostRedirectError:
        raise
    except FetchError as exc:
        raise FetchError(f"{absence}: {exc}") from exc
    try:
        metadata = json.loads(metadata_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError(f"{absence}: GitHub API вернул некорректный JSON") from exc
    if not isinstance(metadata, dict):
        raise FetchError(f"{absence}: GitHub API вернул некорректные метаданные")
    download_url = metadata.get("download_url")
    if not isinstance(download_url, str) or not download_url:
        raise FetchError(f"{absence}: GitHub API не вернул download_url")
    parsed = _parse_github_readme_download_url(download_url, repo)
    if parsed is None:
        raise FetchError(
            f"{absence}: GitHub API вернул некорректный download_url "
            f"{_display_url(download_url)}"
        )
    raw_path = metadata.get("path")
    metadata_path: str | None = None
    if raw_path is not None:
        metadata_path = _validate_github_api_path(raw_path)
        if metadata_path is None:
            raise FetchError(
                f"{absence}: GitHub API вернул некорректный path "
                f"{raw_path!r}"
            )
    metadata_ref = _github_api_ref(metadata)
    if metadata_ref is not None and metadata_path is not None:
        ref, path = metadata_ref, metadata_path
    else:
        ref, path = parsed
    doc = _GitHubDoc(repo=repo, ref=ref, path=path)
    result = session.fetch_text(
        doc.raw_url,
        accept=accept,
        allowed_hosts=settings.GITHUB_PAGE_HOSTS,
    )
    assert result is not None
    return ref, path, result[0]


def _unavailable_article(
    url: str, *, reason: str, title: str = "Недоступный материал"
) -> Article:
    display_url = _display_url(url)
    note = "Материал недоступен"
    if reason:
        note += f": {reason}"
    return Article(
        title=title,
        author="",
        published=None,
        published_text="",
        lang=settings.DEFAULT_LANG,
        genre=settings.DEFAULT_GENRE,
        source_url=display_url,
        annotation=None,
        blocks=[
            Paragraph([Text(note)]),
            Paragraph([Link(display_url, [Text(display_url)])]),
        ],
    )


def _collection_book(
    chapters: list[Article],
    *,
    title: str,
    source_url: str,
    lang: str = "",
    genre: str = "",
) -> Book:
    authors: list[str] = []
    for chapter in chapters:
        author = chapter.author.strip()
        if author and author not in authors:
            authors.append(author)
    if not authors:
        authors.append(settings.NEUTRAL_AUTHOR)
    first = chapters[0]
    return Book(
        title=title or first.title,
        authors=authors,
        lang=lang or first.lang or settings.DEFAULT_LANG,
        genre=genre or first.genre or settings.DEFAULT_GENRE,
        source_url=source_url,
        chapters=chapters,
    )


def _convert_github(
    repo: _GitHubRepo,
    *,
    source_url: str,
    crawl: bool,
    images: bool,
    client: httpx.Client | None,
    timeout: float,
    warnings: list[str],
    extra_image_hosts: frozenset[str] = frozenset(),
) -> ConversionResult:
    with _use_client(client, timeout) as http_client:
        session = _CrawlSession(client=http_client, timeout=timeout)
        try:
            ref, readme_path, readme_text = _discover_github_readme(session, repo)
        except _CrossHostRedirectError as exc:
            warnings.append(f"Недоступен документ {repo.url}: {exc}")
            placeholder = _unavailable_article(
                repo.url, reason=str(exc), title=repo.slug
            )
            if crawl:
                book = _collection_book(
                    [placeholder], title=placeholder.title, source_url=repo.url
                )
                return ConversionResult(render_book_fb2(book), warnings)
            return ConversionResult(render_fb2(placeholder), warnings)
        start_doc = _GitHubDoc(repo=repo, ref=ref, path=readme_path)
        if not crawl:
            article = _github_article(
                start_doc,
                readme_text,
                source_url=repo.url,
                include_images=images,
                warnings=warnings,
            )
            articles = [article]
            if images:
                _process_images(
                    articles,
                    client=http_client,
                    timeout=timeout,
                    warnings=warnings,
                    extra_image_hosts=extra_image_hosts,
                    session=session,
                )
            return ConversionResult(render_fb2(article), warnings)

        articles: list[Article] = []
        queue: list[tuple[_GitHubDoc, int, str | None]] = [
            (start_doc, 0, readme_text)
        ]
        scheduled: set[str] = {start_doc.path}
        while queue:
            doc, depth, preloaded = queue.pop(0)
            if preloaded is not None:
                markdown = preloaded
            else:
                try:
                    fetched = session.fetch_text(
                        doc.raw_url,
                        accept="text/markdown,text/plain;q=0.9,*/*;q=0.5",
                        allowed_hosts=settings.GITHUB_PAGE_HOSTS,
                    )
                    assert fetched is not None
                    markdown = fetched[0]
                except CrawlLimitError:
                    raise
                except FetchError as exc:
                    warnings.append(
                        f"Недоступен документ {doc.blob_url}: {exc}"
                    )
                    articles.append(
                        _unavailable_article(
                            doc.blob_url,
                            reason=str(exc),
                            title=posixpath.basename(doc.path),
                        )
                    )
                    continue
            try:
                article = _github_article(
                    doc,
                    markdown,
                    source_url=repo.url if doc is start_doc else doc.blob_url,
                    include_images=images,
                    warnings=warnings,
                )
            except ExtractionError as exc:
                if doc is start_doc:
                    raise
                warnings.append(f"Недоступен документ {doc.blob_url}: {exc}")
                articles.append(
                    _unavailable_article(
                        doc.blob_url,
                        reason=str(exc),
                        title=posixpath.basename(doc.path),
                    )
                )
                continue
            articles.append(article)
            if depth >= settings.CRAWL_MAX_DEPTH:
                continue
            for link in _iter_block_links(article.blocks):
                target_path = _parse_github_doc_link(link.href, repo, ref)
                if target_path is None or target_path in scheduled:
                    continue
                if len(scheduled) >= settings.CRAWL_MAX_DOCUMENTS:
                    raise CrawlLimitError(
                        "Превышен лимит документов обхода "
                        f"({settings.CRAWL_MAX_DOCUMENTS})"
                    )
                scheduled.add(target_path)
                queue.append(
                    (
                        _GitHubDoc(repo=repo, ref=ref, path=target_path),
                        depth + 1,
                        None,
                    )
                )

        if images:
            _process_images(
                articles,
                client=http_client,
                timeout=timeout,
                warnings=warnings,
                extra_image_hosts=extra_image_hosts,
                session=session,
            )
        book = _collection_book(
            articles,
            title=articles[0].title,
            source_url=repo.url,
        )
        return ConversionResult(render_book_fb2(book), warnings)


# ---------------------------------------------------------------------------
# Image downloading and processing


class _ImageSkip(Exception):
    pass


class _ImageTooLarge(Exception):
    pass




def _sniff_image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None




def _normalize_image_hosts(values: Sequence[str] | None) -> frozenset[str]:
    result: set[str] = set()
    for raw in values or ():
        value = str(raw).strip().lower()
        if (
            not value
            or "://" in value
            or any(char in value for char in "*/\\:@?#[]")
            or any(char.isspace() for char in value)
        ):
            raise SourceError(
                f"Некорректный хост для --image-host: {raw!r} "
                "(ожидается точное имя хоста без схемы, порта и масок)"
            )
        with_scheme = f"https://{value}/"
        if not is_http_url(with_scheme):
            raise SourceError(
                f"Некорректный хост для --image-host: {raw!r}"
            )
        parts = urlsplit(with_scheme)
        if (parts.hostname or "").lower() != value or parts.path != "/":
            raise SourceError(
                f"Некорректный хост для --image-host: {raw!r}"
            )
        result.add(value)
    return frozenset(result)


def _fetch_image_bytes(
    client: httpx.Client,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    timeout: float,
    max_bytes: int,
    session: _CrawlSession | None = None,
) -> tuple[bytes, str]:
    current = url
    headers = {
        "User-Agent": settings.USER_AGENT,
        "Accept": "image/jpeg,image/png,image/gif,image/*;q=0.5,*/*;q=0.2",
    }
    for _redirect in range(6):
        if not is_http_url(current):
            raise _ImageSkip("некорректный URL изображения")
        parts = urlsplit(current)
        host = (parts.hostname or "").lower()
        if not _host_allowed(host, allowed_hosts):
            raise _ImageSkip(f"домен {host} не разрешён")
        if session is not None:
            session._wait_for_host(current)
        try:
            with client.stream(
                "GET",
                current,
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise _ImageSkip("редирект без Location")
                    current = urljoin(current, location)
                    continue
                if not (200 <= status < 300):
                    reason = (
                        f" {response.reason_phrase}"
                        if response.reason_phrase
                        else ""
                    )
                    raise _ImageSkip(
                        f"сервер вернул HTTP {status}{reason}"
                    )
                content_type = (
                    (response.headers.get("content-type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                content_type = settings._IMAGE_MIME_ALIASES.get(content_type, content_type)
                is_generic_mime = content_type in settings.IMAGE_GENERIC_MIME_TYPES
                if not is_generic_mime and content_type not in settings.IMAGE_ALLOWED_TYPES:
                    raise _ImageSkip(
                        f"неподдерживаемый тип {content_type or 'не указан'}"
                    )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise _ImageTooLarge
                    chunks.append(chunk)
                data = b"".join(chunks)
                actual_type = _sniff_image_type(data)
                if actual_type is None:
                    raise _ImageSkip("неподдерживаемая сигнатура изображения")
                if not is_generic_mime and actual_type != content_type:
                    raise _ImageSkip(
                        f"тип {content_type} не совпадает с сигнатурой {actual_type}"
                    )
                return data, actual_type
        except (_ImageSkip, _ImageTooLarge):
            raise
        except httpx.TimeoutException as exc:
            raise _ImageSkip(
                f"превышен таймаут ({timeout:g} с)"
            ) from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, ValueError) as exc:
            raise _ImageSkip(f"ошибка загрузки: {exc}") from exc
    raise _ImageSkip("слишком много редиректов")


def _image_hosts_for_article(
    source_url: str, extra_hosts: frozenset[str] = frozenset()
) -> frozenset[str]:
    try:
        host = (urlsplit(source_url).hostname or "").lower()
    except ValueError:
        host = ""
    hosts = set(settings.IMAGE_EXTERNAL_ALLOWLIST)
    hosts.update(extra_hosts)
    if host in ("habr.com", "www.habr.com"):
        hosts.update(settings.IMAGE_HOSTS_BY_SITE["habr"])
    elif host in ("github.com", "www.github.com", "raw.githubusercontent.com"):
        hosts.update(settings.IMAGE_HOSTS_BY_SITE["github"])
    elif host:
        hosts.add(host)
    return frozenset(hosts)


@dataclass(slots=True)
class _ImageBudget:
    count: int = 0
    total_bytes: int = 0
    exhausted: bool = False
    cache: dict[str, tuple[bytes, str] | None] = field(default_factory=dict)


@dataclass(slots=True)
class _ImageProcessingContext:
    client: httpx.Client
    timeout: float
    warnings: list[str]
    budget: _ImageBudget
    allowed_hosts: frozenset[str]
    session: _CrawlSession


def _resolve_image(
    image: Image, ctx: _ImageProcessingContext
) -> Image:
    display = _display_url(image.src)
    if not is_http_url(image.src):
        ctx.warnings.append(
            f"Пропущено изображение {display}: поддерживаются только HTTP(S)-URL"
        )
        return image
    parts = urlsplit(image.src)
    host = (parts.hostname or "").lower()
    if not _host_allowed(host, ctx.allowed_hosts):
        ctx.warnings.append(
            f"Пропущено изображение {display}: домен {host} не разрешён"
        )
        return image
    key = _normalize_image_url(image.src)
    budget = ctx.budget
    if key in budget.cache:
        cached = budget.cache[key]
        if cached is None:
            return image
        data, content_type = cached
        return replace(image, data=data, content_type=content_type)
    if budget.exhausted:
        return image
    if budget.count >= settings.IMAGE_MAX_COUNT:
        budget.exhausted = True
        ctx.warnings.append(
            f"Исчерпан лимит изображений ({settings.IMAGE_MAX_COUNT}), "
            "дальнейшие изображения пропущены"
        )
        return image
    remaining = settings.IMAGE_MAX_TOTAL_BYTES - budget.total_bytes
    if remaining <= 0:
        budget.exhausted = True
        ctx.warnings.append(
            "Исчерпан общий лимит размера изображений "
            f"({settings.IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
            "дальнейшие изображения пропущены"
        )
        return image
    limit = min(settings.IMAGE_MAX_BYTES, remaining)
    try:
        data, content_type = _fetch_image_bytes(
            ctx.client,
            image.src,
            allowed_hosts=ctx.allowed_hosts,
            timeout=ctx.timeout,
            max_bytes=limit,
            session=ctx.session,
        )
    except _ImageTooLarge:
        if remaining < settings.IMAGE_MAX_BYTES:
            budget.exhausted = True
            budget.cache[key] = None
            ctx.warnings.append(
                "Исчерпан общий лимит размера изображений "
                f"({settings.IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
                "дальнейшие изображения пропущены"
            )
            return image
        budget.cache[key] = None
        ctx.warnings.append(
            f"Пропущено изображение {display}: превышен лимит "
            f"{settings.IMAGE_MAX_BYTES // (1024 * 1024)} MiB"
        )
        return image
    except _ImageSkip as exc:
        budget.cache[key] = None
        ctx.warnings.append(f"Пропущено изображение {display}: {exc}")
        return image
    if budget.total_bytes + len(data) > settings.IMAGE_MAX_TOTAL_BYTES:
        budget.exhausted = True
        budget.cache[key] = None
        ctx.warnings.append(
            "Исчерпан общий лимит размера изображений "
            f"({settings.IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
            "дальнейшие изображения пропущены"
        )
        return image
    budget.count += 1
    budget.total_bytes += len(data)
    budget.cache[key] = (data, content_type)
    return replace(image, data=data, content_type=content_type)


def _process_image_inlines(
    inlines: list[Inline], ctx: _ImageProcessingContext
) -> list[Inline]:
    result: list[Inline] = []
    for node in inlines:
        if isinstance(node, Image):
            result.append(_resolve_image(node, ctx))
        elif isinstance(node, _INLINE_WRAPPERS):
            result.append(
                replace(
                    node,
                    children=_process_image_inlines(node.children, ctx),
                )
            )
        else:
            result.append(node)
    return result


def _process_image_blocks(
    blocks: list[Block], ctx: _ImageProcessingContext
) -> list[Block]:
    result: list[Block] = []
    for block in blocks:
        if isinstance(block, Image):
            result.append(_resolve_image(block, ctx))
        elif isinstance(block, Paragraph):
            result.append(
                replace(
                    block,
                    inlines=_process_image_inlines(block.inlines, ctx),
                )
            )
        elif isinstance(block, Subtitle):
            result.append(
                replace(
                    block,
                    inlines=_process_image_inlines(block.inlines, ctx),
                )
            )
        elif isinstance(block, ListBlock):
            items: list[ListItem] = []
            for item in block.items:
                items.append(
                    replace(
                        item,
                        inlines=_process_image_inlines(item.inlines, ctx),
                        children=[
                            _process_image_blocks([child], ctx)[0]
                            for child in item.children
                        ],
                    )
                )
            result.append(replace(block, items=items))
        elif isinstance(block, TableBlock):
            # Tables render as ASCII text; images keep alt/caption text only,
            # so no binary needs to be downloaded for them.
            result.append(block)
        else:
            result.append(block)
    return result


def _process_images(
    articles: list[Article],
    *,
    client: httpx.Client | None,
    timeout: float,
    warnings: list[str],
    extra_image_hosts: frozenset[str] = frozenset(),
    session: _CrawlSession | None = None,
) -> None:
    with _use_client(client, timeout) as http_client:
        active_session = session or _CrawlSession(
            client=http_client, timeout=timeout
        )
        budget = _ImageBudget()
        for article in articles:
            ctx = _ImageProcessingContext(
                client=http_client,
                timeout=timeout,
                warnings=warnings,
                budget=budget,
                allowed_hosts=_image_hosts_for_article(
                    article.source_url, extra_image_hosts
                ),
                session=active_session,
            )
            article.blocks = _process_image_blocks(article.blocks, ctx)


# ---------------------------------------------------------------------------
# Bounded Habr crawl


def _convert_habr_crawl(
    seed_url: str,
    *,
    images: bool,
    client: httpx.Client | None,
    timeout: float,
    warnings: list[str],
    preloaded_article: Article | None = None,
    extra_image_hosts: frozenset[str] = frozenset(),
) -> ConversionResult:
    with _use_client(client, timeout) as http_client:
        session = _CrawlSession(client=http_client, timeout=timeout)
        if preloaded_article is not None:
            seed_article = preloaded_article
        else:
            try:
                fetched = session.fetch_text(
                    seed_url,
                    accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    allowed_hosts=settings.HABR_PAGE_HOSTS,
                )
                assert fetched is not None
                html, final_url = fetched
                seed_article = extract_article(
                    html, final_url, include_images=images
                )
            except CrawlLimitError:
                raise
            except _CrossHostRedirectError as exc:
                warnings.append(f"Недоступна страница {seed_url}: {exc}")
                placeholder = _unavailable_article(seed_url, reason=str(exc))
                book = _collection_book(
                    [placeholder], title=placeholder.title, source_url=seed_url
                )
                return ConversionResult(render_book_fb2(book), warnings)
        seed_ref = _parse_habr_article_url(seed_article.source_url)
        if seed_ref is None:
            seed_ref = _parse_habr_article_url(seed_url)
        allowed_blog: str | None
        if seed_ref is not None:
            allowed_blog = seed_ref.blog.casefold()
            seed_key = _article_key(seed_ref.blog, seed_ref.article_id)
        else:
            bare_id = _parse_habr_bare_article_id(
                seed_article.source_url
            ) or _parse_habr_bare_article_id(seed_url)
            if bare_id is None:
                raise ExtractionError(
                    "Стартовая страница обхода не является статьёй Habr: "
                    f"{_display_url(seed_url)}"
                )
            first_ref = next(
                (
                    ref
                    for link in _iter_block_links(seed_article.blocks)
                    if (ref := _parse_habr_article_url(link.href)) is not None
                ),
                None,
            )
            allowed_blog = first_ref.blog.casefold() if first_ref is not None else None
            seed_key = ("", bare_id)
        scheduled: set[tuple[str, str]] = {seed_key}
        queue: list[tuple[str, int, Article | None]] = [
            (seed_article.source_url, 0, seed_article)
        ]
        chapters: list[Article] = []
        while queue:
            url, depth, preloaded = queue.pop(0)
            if preloaded is not None:
                article = preloaded
            else:
                try:
                    fetched = session.fetch_text(
                        url,
                        accept=(
                            "text/html,application/xhtml+xml;"
                            "q=0.9,*/*;q=0.8"
                        ),
                        allowed_hosts=settings.HABR_PAGE_HOSTS,
                    )
                    assert fetched is not None
                    html, final_url = fetched
                    article = extract_article(
                        html, final_url, include_images=images
                    )
                except CrawlLimitError:
                    raise
                except (FetchError, ExtractionError) as exc:
                    warnings.append(
                        f"Недоступна страница {url}: {exc}"
                    )
                    chapters.append(
                        _unavailable_article(url, reason=str(exc))
                    )
                    continue
            chapters.append(article)
            if depth >= settings.CRAWL_MAX_DEPTH:
                continue
            for link in _iter_block_links(article.blocks):
                ref = _parse_habr_article_url(link.href)
                if ref is None:
                    continue
                if allowed_blog is not None and ref.blog.casefold() != allowed_blog:
                    continue
                key = _article_key(ref.blog, ref.article_id)
                if key in scheduled:
                    continue
                if len(scheduled) >= settings.CRAWL_MAX_DOCUMENTS:
                    raise CrawlLimitError(
                        "Превышен лимит документов обхода "
                        f"({settings.CRAWL_MAX_DOCUMENTS})"
                    )
                scheduled.add(key)
                queue.append((ref.canonical_url, depth + 1, None))

        if images:
            _process_images(
                chapters,
                client=http_client,
                timeout=timeout,
                warnings=warnings,
                extra_image_hosts=extra_image_hosts,
                session=session,
            )
        book = _collection_book(
            chapters,
            title=seed_article.title,
            source_url=seed_article.source_url,
            lang=seed_article.lang,
            genre=seed_article.genre,
        )
        return ConversionResult(render_book_fb2(book), warnings)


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
