"""HTML extraction into the article block model."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag

from html2fb2 import settings
from html2fb2.errors import ExtractionError
from html2fb2.fetch import _display_url
from html2fb2.model import (
    Article,
    Block,
    ChapterLink,
    CodeBlock,
    Image,
    Inline,
    Link,
    ListBlock,
    ListItem,
    Paragraph,
    SectionHeading,
    Subtitle,
    Text,
    _INLINE_WRAPPERS,
)
from html2fb2.text import (
    _clean_published_text,
    _element_text,
    _inline_plain_text,
    _normalize_author,
    _normalize_space,
    _parse_date_text,
    _russian_date_text,
)

from html2fb2.html_blocks import (
    _GENERIC_BOILERPLATE_SELECTOR,
    _canonical_url,
    _detect_language,
    _extract_code_text,
    _extract_inlines,
    _find_annotation_generic,
    _find_author_generic,
    _find_date_generic,
    _find_meta,
    _normalize_inlines,
    _page_title,
    _resolve_link,
    _walk_blocks,
)

# ---------------------------------------------------------------------------
# Habr article extraction and multi-part books


_HABR_ARTICLE_PATH_RE = re.compile(
    r"^/ru/(?:company/(?P<old_blog>[^/]+)/blog|"
    r"companies/(?P<new_blog>[^/]+)/articles)/(?P<article_id>\d+)/?$"
)
_HABR_PART_LABEL_RE = re.compile(
    r"^Часть\s+(\d+)\s*\.\s*(.+?)\s*$", re.IGNORECASE
)
_HABR_PART_TITLE_RE = re.compile(
    r"(?<!\w)Часть\s+(\d+)\s*\.\s*(.+?)\s*$", re.IGNORECASE
)
_HABR_OTHER_PARTS_CAPTION_RE = re.compile(
    r"(?:другие|остальные)\s+части(?:\s+(?:серии|книги))?\s*[:.]?\s*",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _HabrArticleRef:
    blog: str
    article_id: str
    canonical_url: str


@dataclass(frozen=True, slots=True)
class _HabrPartCandidate:
    part: str
    title: str
    url: str
    blog: str
    article_id: str


def _parse_habr_article_url(url: str) -> _HabrArticleRef | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() not in ("habr.com", "www.habr.com"):
        return None
    match = _HABR_ARTICLE_PATH_RE.match(parts.path)
    if match is None:
        return None
    blog = match.group("old_blog") or match.group("new_blog") or ""
    article_id = match.group("article_id")
    if not blog or not article_id:
        return None
    canonical = f"https://habr.com/ru/companies/{blog}/articles/{article_id}/"
    return _HabrArticleRef(blog=blog, article_id=article_id, canonical_url=canonical)


def _normalize_part_number_digits(raw: str) -> str:
    """Normalize a decimal part number string: strip leading zeros, keep "0"."""
    return raw.lstrip("0") or "0"


_HABR_BARE_ARTICLE_PATH_RE = re.compile(r"^/ru/articles/(?P<article_id>\d+)/?$")


def _parse_habr_bare_article_id(url: str) -> str | None:
    """Return the article id for a bare /ru/articles/<id>/ crawl seed URL."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() not in ("habr.com", "www.habr.com"):
        return None
    match = _HABR_BARE_ARTICLE_PATH_RE.match(parts.path)
    return match.group("article_id") if match is not None else None


def _parse_part_label_raw(text: str) -> tuple[str, str] | None:
    """Parse a "Часть N. Title" link label without converting N to int.

    The normalized decimal string is returned so candidate links can be
    collected without parsing arbitrarily long digit strings. The length and
    ``_MAX_HABR_PART`` limits are enforced later by the strict part-number
    conversion, once the page is confirmed as a series or a title is checked.
    Part 0 is rejected here because it can never name a chapter.
    """
    match = _HABR_PART_LABEL_RE.match(_normalize_space(text))
    if match is None:
        return None
    part = _normalize_part_number_digits(match.group(1))
    if part == "0":
        return None
    return part, match.group(2).strip()


def _parse_part_label(text: str) -> tuple[int, str] | None:
    raw_label = _parse_part_label_raw(text)
    if raw_label is None:
        return None
    part = _parse_part_number(raw_label[0])
    if part is None:
        return None
    return part, raw_label[1]


def _parse_part_title(title: str) -> tuple[int, str] | None:
    match = _HABR_PART_TITLE_RE.search(_normalize_space(title))
    if match is None:
        return None
    part = _parse_part_number(match.group(1))
    if part is None:
        return None
    return part, match.group(2).strip()


def _same_heading_text(left: str, right: str) -> bool:
    return _normalize_space(left).casefold() == _normalize_space(right).casefold()


def _article_key(blog: str, article_id: str) -> tuple[str, str]:
    return (blog.casefold(), article_id)


def _book_title_from_chapter_title(title: str) -> str:
    normalized = _normalize_space(title)
    match = _HABR_PART_TITLE_RE.search(normalized)
    if match is not None:
        prefix = normalized[: match.start()].strip(" .:-—–")
        if prefix:
            return prefix
    return normalized


_OTHER_PARTS_CAPTION_TAGS = ("p", "h3", "h4", "h5", "h6")


def _is_other_parts_caption_text(text: str) -> bool:
    return _HABR_OTHER_PARTS_CAPTION_RE.fullmatch(_normalize_space(text)) is not None


_NESTED_CAPTION_CONTAINERS = ("li", "ul", "ol", "table", "pre")

_MAX_HABR_PART = 1000


def _part_number_value(raw: str) -> int:
    """Convert a decimal part string to int, enforcing the size limit.

    The length check runs before ``int()`` so oversized digit strings from
    untrusted HTML are rejected without allocating a large integer.
    """
    normalized = _normalize_part_number_digits(raw)
    if len(normalized) > len(str(_MAX_HABR_PART)):
        raise ExtractionError(f"Слишком большой номер части: {normalized[:16]}…")
    part = int(normalized)
    if part > _MAX_HABR_PART:
        raise ExtractionError(
            f"Слишком большой номер части: {part} (максимум {_MAX_HABR_PART})"
        )
    return part


def _parse_part_number(raw: str) -> int | None:
    part = _part_number_value(raw)
    if part < 1:
        return None
    return part


def _body_has_other_parts_caption(body: Tag) -> bool:
    """Return True if the body has a top-level "Другие части" caption.

    The same forms are recognized as in the converted blocks: paragraphs
    (including fully bold ones) and h3-h6 subtitles. Captions nested in
    list items, tables or code never become top-level blocks, so they do
    not count.
    """
    for element in body.find_all(_OTHER_PARTS_CAPTION_TAGS):
        if element.find_parent(_NESTED_CAPTION_CONTAINERS) is not None:
            continue
        if _is_other_parts_caption_text(_element_text(element)):
            return True
    return False


def _extract_habr_chapter_links(
    body: Tag, base_url: str
) -> list[ChapterLink]:
    """Return chapter links when the body shows evidence of a real series.

    Conflicting links are always an error, even for a single part number:
    one part must not point to different articles and one article must not
    be listed as different parts. A single consistent stray "Часть N" link
    to the same blog is not enough to enter book mode: the page must either
    carry a "Другие части" caption or link to at least two distinct parts.
    """
    source_ref = _parse_habr_article_url(base_url)
    candidates: list[_HabrPartCandidate] = []
    for anchor in body.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        resolved = _resolve_link(href, base_url)
        if resolved is None:
            continue
        ref = _parse_habr_article_url(resolved)
        if ref is None:
            continue
        label = _parse_part_label_raw(_element_text(anchor))
        if label is None:
            continue
        part, title = label
        candidates.append(
            _HabrPartCandidate(
                part=part,
                title=title,
                url=resolved,
                blog=ref.blog,
                article_id=ref.article_id,
            )
        )
    if not candidates:
        return []
    if source_ref is not None:
        candidates = [
            candidate
            for candidate in candidates
            if candidate.blog.casefold() == source_ref.blog.casefold()
        ]
    else:
        counts: dict[str, int] = {}
        for candidate in candidates:
            key = candidate.blog.casefold()
            counts[key] = counts.get(key, 0) + 1
        top_blog = max(counts, key=lambda key: counts[key])
        candidates = [
            candidate
            for candidate in candidates
            if candidate.blog.casefold() == top_blog
        ]

    by_part: dict[str, _HabrPartCandidate] = {}
    by_article: dict[tuple[str, str], _HabrPartCandidate] = {}
    for candidate in candidates:
        article_key = _article_key(candidate.blog, candidate.article_id)
        existing_part = by_part.get(candidate.part)
        existing_article = by_article.get(article_key)
        if existing_part is not None:
            if _article_key(
                existing_part.blog, existing_part.article_id
            ) != article_key:
                raise ExtractionError(
                    f"Конфликт списка частей: часть {candidate.part} указывает "
                    "на разные статьи"
                )
            if not _same_heading_text(existing_part.title, candidate.title):
                raise ExtractionError(
                    f"Конфликт списка частей: у части {candidate.part} "
                    "разные названия"
                )
            continue
        if existing_article is not None:
            if existing_article.part != candidate.part:
                raise ExtractionError(
                    f"Конфликт списка частей: статья {candidate.article_id} указана "
                    f"как части {existing_article.part} и {candidate.part}"
                )
            if not _same_heading_text(existing_article.title, candidate.title):
                raise ExtractionError(
                    f"Конфликт списка частей: у статьи {candidate.article_id} "
                    "разные названия"
                )
            continue
        by_part[candidate.part] = candidate
        by_article[article_key] = candidate

    distinct_parts = set(by_part)
    if len(distinct_parts) < 2 and not (
        distinct_parts and _body_has_other_parts_caption(body)
    ):
        return []
    chapters: dict[int, ChapterLink] = {}
    for raw_part, candidate in by_part.items():
        # _parse_part_label_raw already rejected "0", so this is always >= 1.
        part = _part_number_value(raw_part)
        chapters[part] = ChapterLink(
            part=part,
            title=candidate.title,
            url=candidate.url,
            blog=candidate.blog,
            article_id=candidate.article_id,
        )
    return [chapters[part] for part in sorted(chapters)]


def _extract_habr_article(
    soup: BeautifulSoup, body: Tag, source_url: str, *, include_images: bool = False
) -> Article:
    base_url = _canonical_url(soup, source_url)
    h1 = None
    for candidate in soup.find_all("h1"):
        if candidate.find_parent(class_="article-formatted-body") is not None:
            continue
        h1 = candidate
        break
    title = _element_text(h1) if h1 is not None else ""
    if not title:
        title = _page_title(soup)
    if not title:
        raise ExtractionError("Не удалось определить заголовок статьи")

    username = soup.select_one(".tm-user-info__username")
    author = _normalize_space(_element_text(username)) if username is not None else ""
    if not author:
        meta_author = _find_meta(soup, "author")
        if meta_author and not meta_author.lower().startswith(("http://", "https://")):
            author = _normalize_author(meta_author)

    time_tag = soup.select_one(".tm-user-info time[datetime]")
    if time_tag is None:
        time_tag = soup.select_one("time[datetime]")
    published: date | None = None
    published_text = ""
    if time_tag is not None:
        raw_date = str(time_tag.get("datetime") or "").strip()
        if not raw_date:
            raw_date = _element_text(time_tag)
        match = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T\s]|$)", raw_date)
        if match is not None:
            try:
                published = date(
                    int(match.group(1)), int(match.group(2)), int(match.group(3))
                )
            except ValueError:
                published = None
        if published is None:
            published = _parse_date_text(raw_date)
        if published is not None:
            published_text = _russian_date_text(published)

    blocks = _walk_blocks(
        body, base_url=base_url, include_h1=True, include_images=include_images
    )
    if not any(not isinstance(block, SectionHeading) for block in blocks):
        raise ExtractionError("В найденном контейнере статьи нет текстового содержимого")
    chapters = _extract_habr_chapter_links(body, base_url)

    return Article(
        title=title,
        author=author,
        published=published,
        published_text=published_text,
        lang=_detect_language(soup),
        genre=settings.DEFAULT_GENRE,
        source_url=base_url,
        annotation=_find_annotation_generic(soup),
        blocks=blocks,
        chapters=chapters,
    )


def _chapter_anchor(part: int) -> str:
    return f"part-{part}"


def _iter_inline_links(nodes: list[Inline]) -> Iterator[Link]:
    for node in nodes:
        if isinstance(node, _INLINE_WRAPPERS):
            if isinstance(node, Link):
                yield node
            yield from _iter_inline_links(node.children)


@dataclass(frozen=True, slots=True)
class _ChapterIndex:
    """Precomputed chapter mapping and article keys for inline link checks."""

    by_part: dict[int, tuple[str, str]]
    article_keys: frozenset[tuple[str, str]]


def _link_chapter_part(link: Link, chapter_index: _ChapterIndex) -> int | None:
    """Return the included chapter number this link addresses, if any.

    Checks run in this order: the href must parse as a Habr article URL, the
    referenced article must belong to the included chapters (O(1) membership
    in the precomputed article-key set), the link text must read "Часть N",
    and chapter N must be registered as that exact article. Other links
    (mirrors, foreign blogs, external sites) are never localized, so no
    dangling anchors.
    """
    ref = _parse_habr_article_url(link.href)
    if ref is None:
        return None
    article_key = _article_key(ref.blog, ref.article_id)
    if article_key not in chapter_index.article_keys:
        return None
    label = _parse_part_label(_inline_plain_text(link.children))
    if label is None:
        return None
    part = label[0]
    key = chapter_index.by_part.get(part)
    if key is None:
        return None
    if key != article_key:
        return None
    return part


def _localize_nav_inlines(
    nodes: list[Inline], chapter_index: _ChapterIndex
) -> list[Inline]:
    localized: list[Inline] = []
    for node in nodes:
        if isinstance(node, Link):
            part = _link_chapter_part(node, chapter_index)
            if part is not None:
                localized.append(replace(node, href=f"#{_chapter_anchor(part)}"))
                continue
        if isinstance(node, _INLINE_WRAPPERS):
            localized.append(
                replace(
                    node,
                    children=_localize_nav_inlines(node.children, chapter_index),
                )
            )
        else:
            localized.append(node)
    return localized


def _localize_navigation_list(
    block: ListBlock, chapter_index: _ChapterIndex
) -> ListBlock:
    return replace(
        block,
        items=[
            replace(
                item,
                inlines=_localize_nav_inlines(item.inlines, chapter_index),
            )
            for item in block.items
        ],
    )


class _RemovedLink:
    """Marker for a chapter link removed from a repeated navigation list."""

    __slots__ = ()


_REMOVED_LINK = _RemovedLink()


def _remove_chapter_links(
    nodes: list[Inline], chapter_index: _ChapterIndex
) -> list[Inline | _RemovedLink]:
    kept: list[Inline | _RemovedLink] = []
    for node in nodes:
        if (
            isinstance(node, Link)
            and _link_chapter_part(node, chapter_index) is not None
        ):
            kept.append(_REMOVED_LINK)
            continue
        if isinstance(node, _INLINE_WRAPPERS):
            node = replace(
                node,
                children=_remove_chapter_links(node.children, chapter_index),
            )
        kept.append(node)
    return kept


def _has_inline_content(nodes: list[Inline]) -> bool:
    for node in nodes:
        if isinstance(node, Text):
            if re.search(r"\w", node.text):
                return True
        elif isinstance(node, (Link, Image)):
            return True
        elif isinstance(node, _INLINE_WRAPPERS) and _has_inline_content(node.children):
            return True
    return False


_ORPHAN_AFTER_PUNCTUATION = ".,;:!?…»)]}"
_ORPHAN_BRACKET_PAIRS = {"(": ")", "[": "]", "{": "}", "«": "»"}
_LINK_BOUNDARY_WS = " \t\r\n\f\v"


def _rstrip_link_ws(text: str) -> str:
    return text.rstrip(_LINK_BOUNDARY_WS)


def _lstrip_link_ws(text: str) -> str:
    return text.lstrip(_LINK_BOUNDARY_WS)


def _contains_removed_link(nodes: Sequence[Inline | _RemovedLink]) -> bool:
    for node in nodes:
        if node is _REMOVED_LINK:
            return True
        if isinstance(node, _INLINE_WRAPPERS) and _contains_removed_link(node.children):
            return True
    return False


def _is_removed_link_separator(text: str) -> bool:
    return re.fullmatch(r"[\s,;]*", text) is not None


def _is_orphan_link_tail(text: str) -> bool:
    return all(
        char.isspace() or char in _ORPHAN_AFTER_PUNCTUATION for char in text
    )


def _has_surviving_inline_content(
    nodes: Sequence[Inline | _RemovedLink], start: int
) -> bool:
    for node in nodes[start:]:
        if node is _REMOVED_LINK:
            continue
        if _has_inline_content([node]):
            return True
    return False


def _cleanup_orphan_punctuation(
    nodes: Sequence[Inline | _RemovedLink],
) -> list[Inline]:
    """Drop punctuation left dangling around removed chapter links.

    Only actual removed links are marked with ``_REMOVED_LINK``; empty
    original wrappers are dropped without becoming markers. Adjacent removed
    links and runs separated by commas/semicolons or whitespace collapse to a
    single marker. Only text directly adjacent to a marker is touched:
    whitespace before trailing punctuation is trimmed, a trailing
    comma/semicolon after the removed links is dropped when only punctuation
    or a bracket follows, and an empty matching bracket pair around the
    removed links is dropped. When an opener directly precedes the removed
    links and a separator plus surviving text follows, the separator is
    dropped; the opener is kept only if its matching closer remains in the
    surviving text, otherwise the opener is dropped so no unbalanced bracket
    remains. When a separator after the removed links is consumed and a
    surviving non-text inline follows, the opener is kept and preceding text is
    separated from that inline by a single space unless it ends with an opener.
    Other text, including unmatched bracket combinations, stays intact.
    """
    resolved: list[Inline | _RemovedLink] = []
    for node in nodes:
        if node is _REMOVED_LINK:
            resolved.append(_REMOVED_LINK)
        elif isinstance(node, Text):
            resolved.append(Text(node.text))
        elif isinstance(node, Image):
            resolved.append(node)
        else:
            had_removed = _contains_removed_link(node.children)
            children = _cleanup_orphan_punctuation(node.children)
            if children:
                resolved.append(replace(node, children=children))
            elif had_removed:
                resolved.append(_REMOVED_LINK)

    collapsed: list[Inline | _RemovedLink] = []
    index = 0
    while index < len(resolved):
        node = resolved[index]
        if node is not _REMOVED_LINK:
            collapsed.append(node)
            index += 1
            continue
        while index + 1 < len(resolved):
            if resolved[index + 1] is _REMOVED_LINK:
                index += 1
                continue
            if (
                index + 2 < len(resolved)
                and isinstance(resolved[index + 1], Text)
                and _is_removed_link_separator(resolved[index + 1].text)
                and resolved[index + 2] is _REMOVED_LINK
            ):
                index += 2
                continue
            break
        collapsed.append(_REMOVED_LINK)
        index += 1
    resolved = collapsed

    for index, node in enumerate(resolved):
        if node is not _REMOVED_LINK:
            continue
        prev = resolved[index - 1] if index > 0 else None
        next_node = resolved[index + 1] if index + 1 < len(resolved) else None
        if not isinstance(prev, Text):
            continue
        if next_node is None:
            prev_text = _rstrip_link_ws(prev.text)
            if prev_text and prev_text[-1] in _ORPHAN_BRACKET_PAIRS:
                resolved[index - 1] = Text(_rstrip_link_ws(prev_text[:-1]))
            continue
        if not isinstance(next_node, Text):
            continue
        prev_text = _rstrip_link_ws(prev.text)
        next_text = _lstrip_link_ws(next_node.text)
        changed = False
        while True:
            if next_text.startswith((",", ";")):
                tail = _lstrip_link_ws(next_text[1:])
                if not tail or tail[0] in _ORPHAN_AFTER_PUNCTUATION:
                    next_text = tail
                    changed = True
                    continue
            if (
                prev_text
                and next_text
                and _ORPHAN_BRACKET_PAIRS.get(prev_text[-1]) == next_text[0]
            ):
                prev_text = _rstrip_link_ws(prev_text[:-1])
                next_text = next_text[1:]
                changed = True
                continue
            break
        surviving_after_separator = (
            not next_text
            and _has_surviving_inline_content(resolved, index + 2)
        )
        if surviving_after_separator:
            if prev_text and prev_text[-1] not in _ORPHAN_BRACKET_PAIRS:
                prev_text += " "
            changed = True
        elif (
            prev_text
            and prev_text[-1] in _ORPHAN_BRACKET_PAIRS
            and next_text.startswith((",", ";"))
        ):
            tail = _lstrip_link_ws(next_text[1:])
            if tail and not _is_orphan_link_tail(tail):
                closer = _ORPHAN_BRACKET_PAIRS[prev_text[-1]]
                if tail.count(closer) - tail.count(prev_text[-1]) >= 1:
                    next_text = tail
                else:
                    opener_text = prev_text[:-1]
                    if opener_text and not opener_text[-1].isspace():
                        opener_text += " "
                    prev_text = opener_text
                    next_text = tail
                changed = True
        elif (
            prev_text
            and prev_text[-1] in _ORPHAN_BRACKET_PAIRS
            and _is_orphan_link_tail(next_text)
        ):
            prev_text = _rstrip_link_ws(prev_text[:-1])
            next_text = ""
            changed = True
        elif next_text and next_text[0] in _ORPHAN_AFTER_PUNCTUATION:
            prev_text = _rstrip_link_ws(prev_text)
            changed = True
        if changed:
            resolved[index - 1] = Text(prev_text)
            resolved[index + 1] = Text(next_text)

    result: list[Inline] = []
    for node in resolved:
        if node is _REMOVED_LINK:
            continue
        if isinstance(node, Text) and not node.text:
            continue
        result.append(node)
    return result


def _strip_navigation_list(
    block: ListBlock, chapter_index: _ChapterIndex
) -> ListBlock | None:
    """Drop chapter links from a repeated navigation list.

    Foreign items, the non-link content of mixed items and nested lists are
    processed recursively. Returns None when nothing is left in the list.
    """
    items: list[ListItem] = []
    for item in block.items:
        inlines = _normalize_inlines(
            _cleanup_orphan_punctuation(
                _remove_chapter_links(item.inlines, chapter_index)
            )
        )
        children: list[ListBlock] = []
        for child in item.children:
            stripped_child = _strip_navigation_list(child, chapter_index)
            if stripped_child is not None:
                children.append(stripped_child)
        if _has_inline_content(inlines) or children:
            items.append(replace(item, inlines=inlines, children=children))
    return replace(block, items=items) if items else None


def _is_parts_navigation_list(
    block: Block,
    chapter_index: _ChapterIndex,
    *,
    captioned: bool = False,
) -> bool:
    """Return True if the list is a "parts" navigation list.

    Not every item has to be a chapter link: the list is recognized when a
    sufficient sign of the series is present — two or more items pointing to
    included chapters without being outnumbered by the rest, or a single
    chapter item directly below the "Другие части" caption.
    """
    if not isinstance(block, ListBlock) or not block.items:
        return False
    chapter_items = 0
    for item in block.items:
        if any(
            _link_chapter_part(link, chapter_index) is not None
            for link in _iter_inline_links(item.inlines)
        ):
            chapter_items += 1
    if chapter_items == 0:
        return False
    if captioned:
        return True
    return chapter_items >= 2 and chapter_items * 2 >= len(block.items)


def _is_other_parts_caption(block: Block) -> bool:
    if not isinstance(block, (Paragraph, Subtitle)):
        return False
    return _is_other_parts_caption_text(_inline_plain_text(block.inlines))


def _clean_chapter_blocks(
    blocks: list[Block],
    *,
    part: int,
    chapter_index: _ChapterIndex,
) -> list[Block]:
    caption_flags = [_is_other_parts_caption(block) for block in blocks]
    nav_flags = [
        _is_parts_navigation_list(
            block,
            chapter_index,
            captioned=index > 0 and caption_flags[index - 1],
        )
        for index, block in enumerate(blocks)
    ]
    # The first navigation list in part 1 is the table of contents. Repeated
    # lists in part 1 and every list in parts 2+ lose only their chapter
    # links/items; they survive when any other content remains.
    repeated_nav = [False] * len(blocks)
    stripped_nav: dict[int, ListBlock | None] = {}
    nav_seen = False
    for index, block in enumerate(blocks):
        if not nav_flags[index]:
            continue
        if part == 1 and not nav_seen:
            nav_seen = True
            continue
        repeated_nav[index] = True
        if isinstance(block, ListBlock):
            stripped_nav[index] = _strip_navigation_list(block, chapter_index)

    cleaned: list[Block] = []
    for index, block in enumerate(blocks):
        if nav_flags[index]:
            if repeated_nav[index]:
                # Drop only the emptied navigation list; keep everything else.
                replacement = stripped_nav.get(index)
                if replacement is not None:
                    cleaned.append(replacement)
                continue
            if isinstance(block, ListBlock):
                block = _localize_navigation_list(block, chapter_index)
            cleaned.append(block)
            continue
        if (
            caption_flags[index]
            and index + 1 < len(blocks)
            and repeated_nav[index + 1]
            and stripped_nav.get(index + 1) is None
        ):
            continue
        cleaned.append(block)
    return cleaned


def _check_chapter_matches(
    article: Article, expected_part: int, expected_title: str, url: str
) -> None:
    display_url = _display_url(url)
    parsed = _parse_part_title(article.title)
    if parsed is None:
        raise ExtractionError(
            f"Не удалось определить номер части в заголовке {article.title!r}: {display_url}"
        )
    part, title = parsed
    if part != expected_part:
        raise ExtractionError(
            f"Загружена часть {part} вместо ожидаемой части {expected_part}: {display_url}"
        )
    if not _same_heading_text(title, expected_title):
        raise ExtractionError(
            f"Заголовок части {part} {title!r} не совпадает с ожидаемым "
            f"{expected_title!r}: {display_url}"
        )


def _missing_parts(parts: set[int]) -> list[int]:
    missing: list[int] = []
    expected = 1
    for part in sorted(parts):
        while expected < part:
            missing.append(expected)
            expected += 1
        expected = part + 1
    return missing


def _raise_part_gap(missing: list[int]) -> None:
    missing_text = ", ".join(str(part) for part in missing)
    if len(missing) == 1:
        raise ExtractionError(
            f"Список частей неполный или с пропусками: отсутствует часть "
            f"{missing_text}"
        )
    raise ExtractionError(
        f"Список частей неполный или с пропусками: отсутствуют части "
        f"{missing_text}"
    )


# ---------------------------------------------------------------------------
# Generic semantic article extraction


def _find_semantic_root(soup: BeautifulSoup) -> Tag | None:
    best: tuple[int, int, Tag] | None = None
    for priority, selector in enumerate(
        ("article", "[itemprop=articleBody]", "main", "[role=main]")
    ):
        for element in soup.select(selector):
            if element.find_parent(["nav", "footer", "aside"]) is not None:
                continue
            text_length = len(_element_text(element))
            if text_length == 0:
                continue
            candidate = (priority, -text_length, element)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
    return best[2] if best is not None else None


def _extract_generic_article(
    soup: BeautifulSoup,
    root: Tag,
    source_url: str,
    *,
    include_images: bool = False,
) -> Article:
    base_url = _canonical_url(soup, source_url)
    h1 = root.find("h1")
    title = _element_text(h1) if h1 is not None else ""
    if not title:
        title = _page_title(soup)
    if not title:
        raise ExtractionError("Не удалось определить заголовок статьи")

    author = _find_author_generic(soup, root)
    published, published_text = _find_date_generic(soup, root)
    lang = _detect_language(soup)
    annotation = _find_annotation_generic(soup)

    for element in root.select(_GENERIC_BOILERPLATE_SELECTOR):
        if element is not root:
            element.decompose()

    blocks = _walk_blocks(root, base_url=base_url, include_images=include_images)
    if not any(not isinstance(block, SectionHeading) for block in blocks):
        raise ExtractionError("В найденном контейнере статьи нет текстового содержимого")

    return Article(
        title=title,
        author=author,
        published=published,
        published_text=published_text,
        lang=lang,
        genre=settings.DEFAULT_GENRE,
        source_url=base_url,
        annotation=annotation,
        blocks=blocks,
    )


# ---------------------------------------------------------------------------
# Pytex / Tilda fallback extraction


def _find_tilda_records(soup: BeautifulSoup) -> list[Tag] | None:
    all_records = soup.find(id="allrecords")
    if all_records is None:
        return None
    if all_records.select_one(".t-text, .t-heading, .t120, .t264") is None:
        return None
    records = [
        record
        for record in all_records.find_all("div", class_="t-rec")
        if record.find_parent("div", class_="t-rec") is None
    ]
    return records or None


def _looks_like_role(text: str) -> bool:
    lower = text.lower().strip()
    if re.search(r"\b(ex-|senior|junior|middle|lead|principal|staff|head|cto|ceo|founder)\b", lower):
        return True
    if re.search(r"\b(engineer|developer|разработчик|инженер|автор)\b", lower):
        return True
    return False


def _is_tilda_boilerplate_record(record: Tag) -> bool:
    classes = " ".join(record.get("class") or []).lower()
    if "uc-scrollmenu" in classes or "footer" in classes:
        return True
    if record.find("nav") is not None or record.select_one(".t450") is not None:
        return True
    if record.select_one(".t185") is not None:
        return True
    text = _element_text(record)
    if "Публичная оферта" in text or "©" in text or "ИНН" in text or "ОГРНИП" in text:
        return True
    return False


def _extract_tilda_article(soup: BeautifulSoup, source_url: str) -> Article:
    records = _find_tilda_records(soup)
    if records is None:
        raise ExtractionError("Не удалось найти контейнер статьи")
    base_url = _canonical_url(soup, source_url)

    hero = next((record for record in records if record.find("h1") is not None), None)
    title = ""
    raw_author = ""
    annotation: str | None = None
    if hero is not None:
        h1 = hero.find("h1")
        if h1 is not None:
            if _element_text(h1):
                title = _element_text(h1)
            elif h1.parent is not None:
                title = _element_text(h1.parent)
        atoms: list[str] = []
        for atom in hero.select(".tn-atom"):
            text = _element_text(atom)
            if text and text not in atoms:
                atoms.append(text)
        if not title:
            title = _find_meta(soup, "og:title") or _page_title(soup)
        for text in atoms:
            if text != title and title not in text:
                raw_author = text
                break
        for text in atoms:
            if text in (title, raw_author) or title in text:
                continue
            if len(text) >= 20 and not _looks_like_role(text):
                annotation = text
                break
    if not title:
        title = _page_title(soup)
    if not title:
        raise ExtractionError("Не удалось определить заголовок статьи")

    if not raw_author and hero is not None:
        raw_author = _find_author_generic(soup, hero)
    if not raw_author:
        raw_author = _find_meta(soup, "author")
    author = _normalize_author(raw_author)
    if annotation is None:
        annotation = _find_annotation_generic(soup)
    lang = _detect_language(soup)

    blocks: list[Block] = []
    published: date | None = None
    published_text = ""

    for record in records:
        if record is hero:
            continue
        if _is_tilda_boilerplate_record(record):
            continue

        if record.select_one(".t120") is not None:
            for heading in record.select("h2, .t120__title"):
                text = _element_text(heading)
                if text:
                    blocks.append(SectionHeading(text))
            for descr in record.select(".t120__descr"):
                inlines = _normalize_inlines(
                    _extract_inlines(descr, base_url=base_url, allow_links=True)
                )
                if inlines:
                    blocks.append(Subtitle(inlines))
            continue

        if record.select_one(".t264") is not None:
            for heading in record.select(".t264__title"):
                inlines = _normalize_inlines(
                    _extract_inlines(heading, base_url=base_url, allow_links=True)
                )
                if inlines:
                    blocks.append(Subtitle(inlines))
            for pre in record.select("pre"):
                code_text = _extract_code_text(pre)
                if code_text:
                    blocks.append(CodeBlock(code_text))
            if not record.find("pre"):
                for code_element in record.select("code"):
                    code_text = _extract_code_text(code_element)
                    if code_text:
                        blocks.append(CodeBlock(code_text))
            continue

        text_divs = record.select(".t-text")
        if not text_divs:
            continue
        if len(text_divs) == 1 and not text_divs[0].find(
            ["p", "ul", "ol", "pre", "h2", "h3", "div"]
        ):
            raw_text = _element_text(text_divs[0])
            if re.match(r"^(?:Опубликовано|Дата публикации)\b", raw_text, re.IGNORECASE):
                parsed = _parse_date_text(raw_text)
                if parsed is not None:
                    published = parsed
                    published_text = _clean_published_text(raw_text)
                continue
        for text_div in text_divs:
            blocks.extend(_walk_blocks(text_div, base_url=base_url))

    if not any(not isinstance(block, SectionHeading) for block in blocks):
        raise ExtractionError("Не удалось извлечь основной текст статьи")

    if published is None:
        published, published_text = _find_date_generic(soup, soup)
    if published is not None and not published_text:
        published_text = _russian_date_text(published)

    return Article(
        title=title,
        author=author,
        published=published,
        published_text=published_text,
        lang=lang,
        genre=settings.DEFAULT_GENRE,
        source_url=base_url,
        annotation=annotation,
        blocks=blocks,
    )


def extract_article(
    html: str, source_url: str, *, include_images: bool = False
) -> Article:
    """Extract the main article content and metadata from HTML."""
    if not html or not html.strip():
        raise ExtractionError("Получен пустой HTML-документ")
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception as exc:  # pragma: no cover - defensive against parser errors
        raise ExtractionError(f"Не удалось разобрать HTML: {exc}") from exc

    if soup.find(["html", "body"]) is None and soup.find(True) is None:
        raise ExtractionError("HTML-документ не содержит разметки")

    habr_body = soup.select_one(".article-formatted-body")
    if habr_body is not None:
        return _extract_habr_article(
            soup, habr_body, source_url, include_images=include_images
        )

    if _find_tilda_records(soup) is not None:
        return _extract_tilda_article(soup, source_url)

    root = _find_semantic_root(soup)
    if root is not None:
        return _extract_generic_article(
            soup, root, source_url, include_images=include_images
        )

    raise ExtractionError(
        "Не удалось найти основной контент статьи: нет семантического контейнера article/main"
    )
