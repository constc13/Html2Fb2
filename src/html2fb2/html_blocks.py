"""Shared HTML block-model extraction and metadata helpers."""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from html2fb2 import settings
from html2fb2.fetch import _display_url, is_http_url
from html2fb2.model import (
    Block,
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
from html2fb2.text import (
    _clean_published_text,
    _element_raw_text,
    _element_text,
    _normalize_author,
    _normalize_space,
    _parse_date_text,
    _russian_date_text,
)


_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "canvas",
    "iframe",
    "object",
    "embed",
    "form",
    "button",
    "select",
    "textarea",
    "input",
    "nav",
    "footer",
    "aside",
    "img",
    "picture",
    "video",
    "audio",
    "source",
    "track",
    "map",
    "area",
}

_SKIP_INLINE_TAGS = _SKIP_TAGS | {"head", "title", "link", "meta", "hr"}

_ANCHOR_ATTR = "data-html2fb2-anchor"
_INTERNAL_LINK_ATTR = "data-html2fb2-internal"


def _heading_anchor(tag: Tag) -> str | None:
    value = tag.get(_ANCHOR_ATTR)
    if not isinstance(value, str) or not value:
        return None
    return value

_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "dd",
    "details",
    "div",
    "dl",
    "dt",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hgroup",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "ul",
}

_CONTAINER_TAGS = {
    "address",
    "article",
    "blockquote",
    "center",
    "dd",
    "details",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "header",
    "hgroup",
    "main",
    "section",
    "summary",
}

_GENERIC_BOILERPLATE_SELECTOR = ", ".join(
    [
        "nav",
        "footer",
        "aside",
        "form",
        "button",
        "svg",
        "canvas",
        "iframe",
        "noscript",
        "script",
        "style",
        "template",
        "[role=navigation]",
        "[role=contentinfo]",
        "[role=complementary]",
        "[role=banner]",
        "[aria-hidden=true]",
        ".social",
        ".sharing",
        ".related",
        ".recommended",
        ".comments",
        ".comment-list",
        ".newsletter",
        ".subscription",
        ".advertisement",
        ".ads",
        ".breadcrumbs",
        ".breadcrumb",
        ".post-tags",
        ".author-bio",
        ".author-card",
        ".byline",
        ".post-meta",
        ".entry-meta",
        ".article-meta",
        ".post-author",
        ".entry-author",
        "[rel=author]",
        ".published",
        ".post-date",
        ".entry-date",
    ]
)


def _collapse_whitespace(text: str) -> str:
    return re.sub(r"[ \t\r\n\f\v]+", " ", text)


def _append_text(nodes: list[Inline], text: str) -> None:
    if not text:
        return
    if nodes and isinstance(nodes[-1], Text):
        nodes[-1].text += text
    else:
        nodes.append(Text(text))


def _normalize_nodes(nodes: list[Inline], prev_space: bool) -> tuple[list[Inline], bool]:
    result: list[Inline] = []
    for node in nodes:
        if isinstance(node, Text):
            text = _collapse_whitespace(node.text)
            if not text:
                continue
            if prev_space:
                text = text.lstrip(" ")
            text = re.sub(r" +", " ", text)
            if not text:
                continue
            _append_text(result, text)
            prev_space = text.endswith(" ")
            continue

        if isinstance(node, Image):
            result.append(node)
            prev_space = False
            continue

        if isinstance(node, _INLINE_WRAPPERS):
            children, new_prev_space = _normalize_nodes(node.children, prev_space)
            if not children:
                prev_space = new_prev_space
                continue
            if isinstance(node, Link):
                new_node: Inline = Link(node.href, children)
            else:
                new_node = type(node)(children)
            result.append(new_node)
            prev_space = new_prev_space

    return result, prev_space


def _rstrip_nodes(nodes: list[Inline]) -> list[Inline]:
    result = list(nodes)
    while result:
        last = result[-1]
        if isinstance(last, Text):
            stripped = last.text.rstrip(" ")
            if stripped:
                last.text = stripped
                break
            result.pop()
            continue
        if not isinstance(last, _INLINE_WRAPPERS):
            break
        children = _rstrip_nodes(last.children)
        if children:
            last.children = children
            break
        result.pop()
    return result


def _normalize_inlines(nodes: list[Inline]) -> list[Inline]:
    normalized, _ = _normalize_nodes(nodes, prev_space=True)
    return _rstrip_nodes(normalized)


def _resolve_link(href: str, base_url: str) -> str | None:
    href = href.strip()
    if not href or href.startswith("#"):
        return None
    lower = href.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:")):
        return None
    if lower.startswith("mailto:"):
        return href
    try:
        resolved = urljoin(base_url, href) if base_url else href
        parts = urlsplit(resolved)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme in ("http", "https") and parts.netloc:
        return _display_url(resolved)
    if scheme == "mailto":
        return resolved
    return None


def _resolve_media_url(src: str, base_url: str) -> str | None:
    value = src.strip()
    if not value:
        return None
    lower = value.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:", "blob:")):
        return None
    try:
        resolved = urljoin(base_url, value) if base_url else value
    except ValueError:
        return None
    return _display_url(resolved)


def _srcset_best_url(srcset: str) -> str | None:
    best: tuple[float, int, str] | None = None
    for index, raw_candidate in enumerate(srcset.split(",")):
        candidate = raw_candidate.strip()
        if not candidate:
            continue
        parts = candidate.split()
        url = parts[0].strip()
        if not url or url.lower().startswith("data:"):
            continue
        score = 1.0
        if len(parts) > 1:
            descriptor = parts[1].strip().lower()
            try:
                if descriptor.endswith("w"):
                    score = float(descriptor[:-1])
                elif descriptor.endswith("x"):
                    score = float(descriptor[:-1]) * 1000.0
            except ValueError:
                score = 1.0
        item = (score, index, url)
        if best is None or item[:2] > best[:2]:
            best = item
    return best[2] if best is not None else None


def _image_from_tag(
    tag: Tag, *, base_url: str, caption: str = ""
) -> Image | None:
    name = (tag.name or "").lower()
    if name == "img":
        src = ""
        srcset = str(tag.get("srcset") or "").strip()
        if srcset:
            src = _srcset_best_url(srcset) or ""
        if not src:
            src = str(tag.get("src") or "").strip()
        alt = _normalize_space(str(tag.get("alt") or ""))
        if not caption:
            caption = _normalize_space(str(tag.get("title") or ""))
    elif name == "picture":
        candidates: list[tuple[float, int, str]] = []
        order = 0
        for source in tag.find_all("source"):
            srcset = str(source.get("srcset") or "").strip()
            if not srcset:
                continue
            for raw_candidate in srcset.split(","):
                candidate = raw_candidate.strip()
                if not candidate:
                    continue
                parts = candidate.split()
                url = parts[0].strip()
                if not url or url.lower().startswith("data:"):
                    continue
                score = 1.0
                if len(parts) > 1:
                    descriptor = parts[1].strip().lower()
                    try:
                        if descriptor.endswith("w"):
                            score = float(descriptor[:-1])
                        elif descriptor.endswith("x"):
                            score = float(descriptor[:-1]) * 1000.0
                    except ValueError:
                        score = 1.0
                candidates.append((score, order, url))
                order += 1
        img = tag.find("img")
        img_srcset = str(img.get("srcset") or "").strip() if img is not None else ""
        if img_srcset:
            best = _srcset_best_url(img_srcset)
            if best:
                candidates.append((0.0, order, best))
                order += 1
        img_src = str(img.get("src") or "").strip() if img is not None else ""
        if img_src:
            candidates.append((-1.0, order, img_src))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], -item[1]))
        src = candidates[-1][2]
        alt = (
            _normalize_space(str(img.get("alt") or ""))
            if img is not None
            else ""
        )
        if not caption and img is not None:
            caption = _normalize_space(str(img.get("title") or ""))
    else:
        return None

    resolved = _resolve_media_url(src, base_url)
    if resolved is None:
        return None
    return Image(src=resolved, alt=alt, caption=caption)


def _image_alt_text(tag: Tag) -> str:
    name = (tag.name or "").lower()
    if name == "img":
        return _normalize_space(str(tag.get("alt") or tag.get("title") or ""))
    if name == "picture":
        img = tag.find("img")
        if img is not None:
            return _normalize_space(str(img.get("alt") or img.get("title") or ""))
    return ""


def _inline_from_tag(
    tag: Tag,
    *,
    base_url: str,
    allow_links: bool,
    include_images: bool = False,
    preserve_image_alt: bool = False,
) -> list[Inline]:
    name = (tag.name or "").lower()
    if include_images and name in ("img", "picture"):
        image = _image_from_tag(tag, base_url=base_url)
        return [image] if image is not None else []
    if name in ("img", "picture") and preserve_image_alt:
        alt = _image_alt_text(tag)
        return [Text(alt)] if alt else []
    if name in _SKIP_INLINE_TAGS:
        return []
    if name == "br":
        return [Text(" ")]
    if name in ("strong", "b"):
        children = _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=allow_links,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
        return [Strong(children)] if children else []
    if name in ("em", "i"):
        children = _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=allow_links,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
        return [Emphasis(children)] if children else []
    if name in ("s", "del", "strike"):
        children = _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=allow_links,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
        return [Strike(children)] if children else []
    if name in ("code", "kbd", "samp", "tt"):
        children = _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=allow_links,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
        return [InlineCode(children)] if children else []
    if name == "sub":
        children = _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=allow_links,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
        return [Sub(children)] if children else []
    if name == "sup":
        children = _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=allow_links,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
        return [Sup(children)] if children else []
    if name == "a":
        href = (tag.get("href") or "").strip()
        if allow_links and href:
            if (
                href.startswith("#")
                and str(tag.get(_INTERNAL_LINK_ATTR) or "") == "1"
            ):
                resolved: str | None = href
            else:
                resolved = _resolve_link(href, base_url)
            if resolved:
                children = _extract_inlines(
                    tag,
                    base_url=base_url,
                    allow_links=False,
                    include_images=include_images,
                    preserve_image_alt=include_images,
                )
                if children:
                    return [Link(resolved, children)]
                return []
        return _extract_inlines(
            tag,
            base_url=base_url,
            allow_links=False,
            include_images=include_images,
            preserve_image_alt=preserve_image_alt,
        )
    return _extract_inlines(
        tag,
        base_url=base_url,
        allow_links=allow_links,
        include_images=include_images,
        preserve_image_alt=preserve_image_alt,
    )


def _extract_inlines(
    node: Tag,
    *,
    base_url: str,
    allow_links: bool = True,
    include_images: bool = False,
    preserve_image_alt: bool = False,
) -> list[Inline]:
    result: list[Inline] = []
    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            if str(child):
                _append_text(result, str(child))
            continue
        if isinstance(child, Tag):
            result.extend(
                _inline_from_tag(
                    child,
                    base_url=base_url,
                    allow_links=allow_links,
                    include_images=include_images,
                    preserve_image_alt=preserve_image_alt,
                )
            )
    return result


def _has_block_children(tag: Tag) -> bool:
    for child in tag.children:
        if isinstance(child, Tag) and (child.name or "").lower() in _BLOCK_TAGS:
            return True
    return False


def _extract_code_text(element: Tag) -> str:
    if (element.name or "").lower() == "pre":
        code = element.find("code")
        source = code if code is not None else element
    else:
        source = element
    text = _element_raw_text(source)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    non_empty = [line for line in lines if line.strip()]
    indent = min(len(line) - len(line.lstrip(" \t")) for line in non_empty)
    return "\n".join("" if not line.strip() else line[indent:] for line in lines)


def _extract_list(
    tag: Tag, *, base_url: str, include_images: bool = False
) -> ListBlock:
    ordered = (tag.name or "").lower() == "ol"
    try:
        start = int(str(tag.get("start", "1")).strip())
    except ValueError:
        start = 1
    list_items = tag.find_all("li", recursive=False)
    result_items: list[ListItem] = []
    for li in list_items:
        inlines: list[Inline] = []
        nested: list[ListBlock] = []
        for child in li.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                if str(child):
                    _append_text(inlines, str(child))
                continue
            if not isinstance(child, Tag):
                continue
            name = (child.name or "").lower()
            if name in ("ul", "ol"):
                nested_block = _extract_list(
                    child, base_url=base_url, include_images=include_images
                )
                if nested_block.items:
                    nested.append(nested_block)
            elif name in ("img", "picture"):
                inlines.extend(
                    _inline_from_tag(
                        child,
                        base_url=base_url,
                        allow_links=True,
                        include_images=include_images,
                        preserve_image_alt=include_images,
                    )
                )
            elif name in _SKIP_INLINE_TAGS:
                continue
            elif name in ("p", "div") and _has_block_children(child):
                sub_inlines = _extract_inlines(
                    child,
                    base_url=base_url,
                    allow_links=True,
                    include_images=include_images,
                    preserve_image_alt=include_images,
                )
                if sub_inlines:
                    if inlines:
                        _append_text(inlines, " ")
                    inlines.extend(sub_inlines)
            else:
                inlines.extend(
                    _inline_from_tag(
                        child,
                        base_url=base_url,
                        allow_links=True,
                        include_images=include_images,
                        preserve_image_alt=include_images,
                    )
                )
        result_items.append(
            ListItem(inlines=_normalize_inlines(inlines), children=nested)
        )
    return ListBlock(ordered=ordered, start=start, items=result_items)


def _int_attr(tag: Tag, name: str) -> int:
    try:
        value = int(str(tag.get(name, "1")).strip())
    except ValueError:
        return 1
    if value <= 0:
        return 1
    return min(value, settings.TABLE_MAX_SPAN)


def _extract_table(
    table: Tag, *, base_url: str, include_images: bool = False
) -> TableBlock | None:
    rows: list[TableRow] = []
    for row in table.find_all("tr"):
        if row.find_parent("table") is not table:
            continue
        cells: list[TableCell] = []
        for cell in row.find_all(["th", "td"], recursive=False):
            inlines = _normalize_inlines(
                _extract_inlines(
                    cell,
                    base_url=base_url,
                    allow_links=True,
                    include_images=include_images,
                    preserve_image_alt=include_images,
                )
            )
            align = (cell.get("align") or "").strip().lower()
            cells.append(
                TableCell(
                    header=(cell.name or "").lower() == "th",
                    inlines=inlines,
                    colspan=_int_attr(cell, "colspan"),
                    rowspan=_int_attr(cell, "rowspan"),
                    align=align if align in ("left", "right", "center") else None,
                )
            )
        if any(cell.inlines for cell in cells):
            rows.append(TableRow(cells))
    return TableBlock(rows) if rows else None


def _walk_blocks(
    container: Tag,
    *,
    base_url: str,
    include_h1: bool = False,
    include_images: bool = False,
) -> list[Block]:
    blocks: list[Block] = []
    inline_buffer: list[Inline] = []

    def flush_inline() -> None:
        normalized = _normalize_inlines(inline_buffer)
        inline_buffer.clear()
        if normalized:
            blocks.append(Paragraph(normalized))

    for child in container.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            text = str(child)
            if text.strip():
                _append_text(inline_buffer, text)
            elif inline_buffer:
                _append_text(inline_buffer, " ")
            continue
        if not isinstance(child, Tag):
            continue

        name = (child.name or "").lower()
        if include_images and name == "figure":
            flush_inline()
            picture = child.find("picture")
            image_tag = picture if picture is not None else child.find("img")
            figure_caption = child.find("figcaption")
            caption = (
                _element_text(figure_caption)
                if figure_caption is not None
                else ""
            )
            image = (
                _image_from_tag(image_tag, base_url=base_url, caption=caption)
                if image_tag is not None
                else None
            )
            if image is not None:
                blocks.append(image)
                continue
        if include_images and name in ("img", "picture"):
            flush_inline()
            image = _image_from_tag(child, base_url=base_url)
            if image is not None:
                blocks.append(image)
            continue
        if name in _SKIP_TAGS:
            continue
        if name == "h1":
            flush_inline()
            anchor = _heading_anchor(child)
            if include_h1 or anchor:
                heading = _element_text(child)
                if heading:
                    blocks.append(
                        SectionHeading(heading, anchor=anchor, level=1)
                    )
            continue
        if name == "h2":
            flush_inline()
            heading = _element_text(child)
            if heading:
                blocks.append(
                    SectionHeading(
                        heading, anchor=_heading_anchor(child), level=2
                    )
                )
            continue
        if name in ("h3", "h4", "h5", "h6"):
            flush_inline()
            anchor = _heading_anchor(child)
            if anchor:
                heading = _element_text(child)
                if heading:
                    blocks.append(
                        SectionHeading(
                            heading,
                            anchor=anchor,
                            level=int(name[1]),
                        )
                    )
                continue
            inlines = _normalize_inlines(
                _extract_inlines(
                    child,
                    base_url=base_url,
                    allow_links=True,
                    include_images=include_images,
                )
            )
            if inlines:
                blocks.append(Subtitle(inlines))
            continue
        if name == "p":
            flush_inline()
            if _has_block_children(child):
                blocks.extend(
                    _walk_blocks(
                        child,
                        base_url=base_url,
                        include_h1=include_h1,
                        include_images=include_images,
                    )
                )
                continue
            inlines = _normalize_inlines(
                _extract_inlines(
                    child,
                    base_url=base_url,
                    allow_links=True,
                    include_images=include_images,
                )
            )
            if inlines:
                if len(inlines) == 1 and isinstance(inlines[0], Strong):
                    # A paragraph that is entirely bold works as a subheading.
                    blocks.append(Subtitle(inlines))
                else:
                    blocks.append(Paragraph(inlines))
            continue
        if name in ("ul", "ol"):
            flush_inline()
            list_block = _extract_list(
                child, base_url=base_url, include_images=include_images
            )
            if list_block.items:
                blocks.append(list_block)
            continue
        if name == "pre":
            flush_inline()
            code_text = _extract_code_text(child)
            if code_text:
                blocks.append(CodeBlock(code_text))
            continue
        if name == "table":
            flush_inline()
            table_block = _extract_table(
                child, base_url=base_url, include_images=include_images
            )
            if table_block is not None:
                blocks.append(table_block)
            continue
        if name == "blockquote":
            flush_inline()
            blocks.extend(
                _walk_blocks(
                    child,
                    base_url=base_url,
                    include_h1=include_h1,
                    include_images=include_images,
                )
            )
            continue
        if name == "hr":
            flush_inline()
            continue
        if name in ("br",):
            if inline_buffer:
                _append_text(inline_buffer, " ")
            continue
        if name == "time" and child.get("datetime") and not inline_buffer:
            continue
        if name in _CONTAINER_TAGS:
            flush_inline()
            if _has_block_children(child):
                blocks.extend(
                    _walk_blocks(
                        child,
                        base_url=base_url,
                        include_h1=include_h1,
                        include_images=include_images,
                    )
                )
            else:
                inlines = _normalize_inlines(
                    _extract_inlines(
                        child,
                        base_url=base_url,
                        allow_links=True,
                        include_images=include_images,
                    )
                )
                if inlines:
                    blocks.append(Paragraph(inlines))
            continue
        inline_buffer.extend(
            _inline_from_tag(
                child,
                base_url=base_url,
                allow_links=True,
                include_images=include_images,
            )
        )

    flush_inline()
    return blocks


# ---------------------------------------------------------------------------
# Metadata extraction


def _find_meta(soup: BeautifulSoup, key: str) -> str:
    key_lower = key.lower()
    for tag in soup.find_all("meta"):
        for attr in ("name", "property", "itemprop"):
            if (tag.get(attr) or "").strip().lower() == key_lower:
                value = _normalize_space(tag.get("content") or "")
                if value:
                    return value
    return ""


def _page_title(soup: BeautifulSoup) -> str:
    og_title = _find_meta(soup, "og:title")
    if og_title:
        return og_title
    if soup.title is not None:
        title = _element_text(soup.title)
        for separator in (" | ", " — ", " – "):
            if separator in title:
                title = title.split(separator, 1)[0].strip()
        if title:
            return title
    return ""


def _canonical_url(soup: BeautifulSoup, source_url: str) -> str:
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        rels = rel if isinstance(rel, list) else str(rel).split()
        if any(str(value).lower() == "canonical" for value in rels):
            href = str(link.get("href") or "").strip()
            if is_http_url(href):
                return _display_url(href)
    og_url = _find_meta(soup, "og:url")
    if og_url and is_http_url(og_url):
        return _display_url(og_url)
    return _display_url(source_url)


def _detect_language(soup: BeautifulSoup) -> str:
    candidates: list[str] = []
    if soup.html is not None:
        candidates.append(str(soup.html.get("lang") or ""))
    candidates.append(_find_meta(soup, "og:locale"))
    for candidate in candidates:
        token = re.split(r"[-_]", candidate.strip())[0].lower() if candidate else ""
        if re.fullmatch(r"[a-z]{2,3}", token):
            return token
    return settings.DEFAULT_LANG


def _find_author_generic(soup: BeautifulSoup, root: Tag) -> str:
    for meta_key in ("author", "article:author", "og:article:author"):
        value = _find_meta(soup, meta_key)
        if value and not value.lower().startswith(("http://", "https://")):
            author = _normalize_author(value)
            if author:
                return author
    selectors = (
        "[rel=author]",
        "[itemprop=author]",
        ".author",
        ".byline",
        ".post-author",
        ".entry-author",
    )
    for selector in selectors:
        for element in root.select(selector):
            text = _element_text(element)
            if text and len(text) <= 80:
                author = _normalize_author(text)
                if author:
                    return author
    return ""


def _find_date_generic(soup: BeautifulSoup, root: Tag) -> tuple[date | None, str]:
    candidates: list[str] = []
    for meta_key in ("article:published_time", "datePublished", "date"):
        value = _find_meta(soup, meta_key)
        if value:
            candidates.append(value)
    for time_tag in root.find_all("time"):
        for attr in ("datetime", "content"):
            value = str(time_tag.get(attr) or "").strip()
            if value:
                candidates.append(value)
        text = _element_text(time_tag)
        if text:
            candidates.append(text)
    for selector in (".date", ".published", ".post-date", ".entry-date", ".pubdate"):
        for element in root.select(selector):
            text = _element_text(element)
            if text:
                candidates.append(text)
    for candidate in candidates:
        parsed = _parse_date_text(candidate)
        if parsed is not None:
            text = _clean_published_text(candidate)
            if re.search(r"\d{4}-\d{2}-\d{2}", text) or not re.search(
                r"[A-Za-zА-Яа-яЁё]", text
            ):
                text = _russian_date_text(parsed)
            return parsed, text
    return None, ""


def _find_annotation_generic(soup: BeautifulSoup) -> str | None:
    for key in ("og:description", "description"):
        value = _find_meta(soup, key)
        if value:
            return value
    return None
