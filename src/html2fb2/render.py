"""FB2 rendering of the extracted article model."""

from __future__ import annotations

import base64
import hashlib
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from pathlib import Path

from lxml import etree

from html2fb2 import __version__, settings
from html2fb2.errors import ConversionError
from html2fb2.fetch import _display_url, _normalize_image_url
from html2fb2.mermaid_assets import MERMAID_ASSETS
from html2fb2.model import (
    Article,
    Block,
    Book,
    CodeBlock,
    Emphasis,
    Image,
    Inline,
    InlineCode,
    Link,
    ListBlock,
    Paragraph,
    SectionHeading,
    Strike,
    Strong,
    Sub,
    Subtitle,
    Sup,
    TableBlock,
    TableCell,
    Text,
    _INLINE_WRAPPERS,
    _chapter_anchor,
)
from html2fb2.text import (
    _inline_plain_text,
    _normalize_space,
    _russian_date_text,
)


def _qn(tag: str) -> str:
    return f"{{{settings.FB2_NS}}}{tag}"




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


def _has_section_anchors(blocks: Sequence[Block]) -> bool:
    return any(
        isinstance(block, SectionHeading) and block.anchor is not None
        for block in blocks
    )


def _split_anchored_sections(
    blocks: list[Block],
) -> list[tuple[SectionHeading | None, list[Block]]]:
    sections: list[tuple[SectionHeading | None, list[Block]]] = []
    heading: SectionHeading | None = None
    content: list[Block] = []
    for block in blocks:
        if isinstance(block, SectionHeading) and block.level <= 2:
            if content or (heading is not None and heading.anchor is not None):
                sections.append((heading, content))
            heading = block
            content = []
        else:
            content.append(block)
    if content or (heading is not None and heading.anchor is not None):
        sections.append((heading, content))
    return sections


@dataclass(slots=True)
class _SectionNode:
    heading: SectionHeading | None
    level: int
    intro: list[Block] = field(default_factory=list)
    children: list["_SectionNode"] = field(default_factory=list)


def _build_anchored_node(
    blocks: Sequence[Block],
    *,
    heading: SectionHeading | None,
    level: int,
) -> _SectionNode:
    root = _SectionNode(heading=heading, level=level)
    stack = [root]
    for block in blocks:
        if isinstance(block, SectionHeading) and block.level > level:
            node = _SectionNode(heading=block, level=block.level)
            while len(stack) > 1 and stack[-1].level >= block.level:
                stack.pop()
            stack[-1].children.append(node)
            stack.append(node)
        else:
            stack[-1].intro.append(block)
    return root


def _render_node_section(parent: etree._Element, node: _SectionNode) -> None:
    section = etree.SubElement(parent, _qn("section"))
    if node.heading is not None and node.heading.anchor:
        section.set("id", node.heading.anchor)
    if node.heading is not None:
        title = etree.SubElement(section, _qn("title"))
        etree.SubElement(title, _qn("p")).text = node.heading.text
    _render_node_content(section, node)


def _render_node_content(section: etree._Element, node: _SectionNode) -> None:
    if node.children:
        if node.intro:
            intro_section = etree.SubElement(section, _qn("section"))
            for block in node.intro:
                _render_block(intro_section, block)
        for child in node.children:
            _render_node_section(section, child)
        return
    for block in node.intro:
        _render_block(section, block)
    if not node.intro and node.heading is not None:
        etree.SubElement(section, _qn("p"))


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
_TABLE_HORIZONTAL = "\u2500"
_TABLE_VERTICAL = "\u2502"


def _pad_text(text: str, width: int) -> str:
    padding = max(0, width - _text_width(text))
    return text + _TABLE_PAD_CHAR * padding


def _table_rule(widths: Sequence[int], left: str, junction: str, right: str) -> str:
    return left + junction.join(_TABLE_HORIZONTAL * width for width in widths) + right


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

    border_width = column_count + 1
    available = max(column_count, settings.TABLE_MAX_WIDTH - border_width)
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

    # Let spanning headers/content expand within the remaining width budget;
    # wider text still wraps inside the available span.
    for (row_index, col), cell in cells_by_position.items():
        if cell.colspan <= 1:
            continue
        span = min(cell.colspan, column_count - col)
        span_width = sum(widths[col : col + span]) + (span - 1)
        deficit = _text_width(cell_texts[(row_index, col)]) - span_width
        expand = min(deficit, max(0, available - sum(widths)))
        if expand > 0:
            extra, remainder = divmod(expand, span)
            for offset in range(span):
                widths[col + offset] += extra
            for offset in range(remainder):
                widths[col + offset] += 1

    lines: list[str] = [
        _table_rule(widths, "\u250c", "\u252c", "\u2510"),
    ]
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
            span_width = sum(widths[col : col + span]) + (span - 1)
            segments.append(
                (_wrap_text(cell_texts[(row_index, col)], span_width), span_width)
            )
            col += span

        row_height = max(len(cell_lines) for cell_lines, _ in segments)
        for line_index in range(row_height):
            cells: list[str] = []
            for cell_lines, segment_width in segments:
                text = cell_lines[line_index] if line_index < len(cell_lines) else ""
                cells.append(_pad_text(text, segment_width))
            line = _TABLE_VERTICAL + _TABLE_VERTICAL.join(cells) + _TABLE_VERTICAL
            lines.append(line.rstrip())
        if row_index == 0 and any(
            cells_by_position[(row_index, col)].header
            for col in range(column_count)
            if (row_index, col) in cells_by_position
        ):
            lines.append(_table_rule(widths, "\u251c", "\u253c", "\u2524"))
    lines.append(_table_rule(widths, "\u2514", "\u2534", "\u2518"))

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


#: Target FB2 reader trims even U+00A0 at line start, so leading indents use
# the same visible filler as tables. shortcut: assumes monospace width of the
# filler; revisit if the reader renders it narrower than a space.
_LEADING_PAD = "\u00b7"


def _preserve_leading_spaces(line: str) -> str:
    """Replace only the leading run of ASCII spaces with visible padding.

    FB2 readers strip leading whitespace (U+00A0 included) when rendering,
    which shifts ASCII/box diagrams to the left. A visible filler keeps the
    columns aligned; interior and trailing spaces stay untouched.
    """
    stripped = line.lstrip(" ")
    indent = len(line) - len(stripped)
    return _LEADING_PAD * indent + stripped


def _code_poem_stanzas(text: str) -> list[list[str]]:
    """Group non-empty code lines into poem stanzas split by blank lines.

    Leading and trailing blank lines are dropped (a stanza needs at least one
    line), and a block with no non-empty lines yields no stanzas.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    stanzas: list[list[str]] = []
    current: list[str] = []
    for line in normalized.split("\n"):
        if line:
            current.append(_preserve_leading_spaces(line))
            continue
        if current:
            stanzas.append(current)
            current = []
    if current:
        stanzas.append(current)
    return stanzas


def _append_code_poem(
    parent: etree._Element, stanzas: Sequence[Sequence[str]]
) -> None:
    if not stanzas:
        return
    poem = etree.SubElement(parent, _qn("poem"))
    for stanza_lines in stanzas:
        stanza = etree.SubElement(poem, _qn("stanza"))
        for line in stanza_lines:
            verse = etree.SubElement(stanza, _qn("v"))
            code = etree.SubElement(verse, _qn("code"))
            code.text = line


_ASSETS_DIR = Path(__file__).with_name("assets")
_DIAGRAM_ASSET = "schema4-run-reliability.png"
_DIAGRAM_ALT = "Схема 4. Как падает надёжность прогона"


@lru_cache(maxsize=None)
def _asset_bytes(name: str) -> bytes:
    return (_ASSETS_DIR / name).read_bytes()


def _read_asset_bytes(
    name: str, warnings: list[str] | None
) -> bytes | None:
    """Read a bundled asset, falling back to text with a safe warning."""
    try:
        return _asset_bytes(name)
    except OSError:
        if warnings is not None:
            warnings.append(
                f"Не удалось встроить изображение {name}: файл ассета недоступен"
            )
        return None


def _mermaid_image(
    block: CodeBlock, warnings: list[str] | None = None
) -> Image | None:
    """Return the bundled PNG for a known Mermaid block, if one exists."""
    normalized = block.text.replace("\r\n", "\n").replace("\r", "\n").strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    asset = MERMAID_ASSETS.get(digest)
    if asset is None:
        return None
    filename, alt = asset
    asset_name = f"mermaid/{filename}"
    data = _read_asset_bytes(asset_name, warnings)
    if data is None:
        return None
    return Image(
        src=f"asset://html2fb2/{asset_name}",
        alt=alt,
        data=data,
        content_type="image/png",
    )


def _code_block_image(
    block: CodeBlock, warnings: list[str] | None = None
) -> Image | None:
    """Render known diagrams as pre-rendered PNG images.

    The FB2 reader collapses runs of spaces, losing the column alignment of
    space-padded ASCII diagrams, and shows Mermaid source as unreadable text.
    Known diagrams are therefore embedded as pre-rendered images; all other
    code blocks keep the text/poem layout.
    """
    normalized = block.text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    has_title = "Вероятность успеха всего прогона" in lines
    has_groups = all(
        any(line.startswith(f"p = {value} ") for line in lines)
        for value in ("0,999", "0,99", "0,95", "0,90")
    )
    if (
        has_title
        and has_groups
        and sum(1 for line in lines if line.strip()) == 17
        and any(line.lstrip().startswith("n=200 ") for line in lines)
    ):
        data = _read_asset_bytes(_DIAGRAM_ASSET, warnings)
        if data is not None:
            return Image(
                src=f"asset://html2fb2/{_DIAGRAM_ASSET}",
                alt=_DIAGRAM_ALT,
                data=data,
                content_type="image/png",
            )
        return None
    return _mermaid_image(block, warnings)


def _apply_block_overrides(
    blocks: Sequence[Block], warnings: list[str] | None = None
) -> list[Block]:
    result: list[Block] = []
    for block in blocks:
        if isinstance(block, CodeBlock):
            image = _code_block_image(block, warnings)
            if image is not None:
                result.append(image)
                continue
        result.append(block)
    return result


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
        _append_code_poem(parent, _code_poem_stanzas(block.text))
    elif isinstance(block, ListBlock):
        _render_list(parent, block, 0)
    elif isinstance(block, TableBlock):
        lines = [_preserve_leading_spaces(line) for line in _table_lines(block)]
        if lines:
            _append_code_poem(parent, [lines])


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
    "poem",
    "stanza",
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


def render_fb2(
    article: Article,
    *,
    document_date: date | None = None,
    warnings: list[str] | None = None,
) -> str:
    """Render an extracted article as an FB2 2.1 XML string."""
    if not article.title.strip():
        raise ConversionError("Нельзя сформировать FB2 без названия статьи")
    blocks = _apply_block_overrides(article.blocks, warnings)
    sections = _split_sections(blocks)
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
    if _has_section_anchors(blocks):
        for heading, section_blocks in _split_anchored_sections(blocks):
            level = heading.level if heading is not None else 2
            node = _build_anchored_node(section_blocks, heading=heading, level=level)
            _render_node_section(body, node)
    else:
        for section_title, section_blocks in sections:
            section = etree.SubElement(body, _qn("section"))
            if section_title is not None:
                title_element = etree.SubElement(section, _qn("title"))
                etree.SubElement(title_element, _qn("p")).text = section_title
            for block in section_blocks:
                _render_block(section, block)
    _append_binaries(root, _collect_binaries([blocks]))

    return _serialize_fb2(root)


def render_book_fb2(
    book: Book,
    *,
    document_date: date | None = None,
    warnings: list[str] | None = None,
) -> str:
    """Render an extracted multi-part book as an FB2 2.1 XML string."""
    if not book.title.strip():
        raise ConversionError("Нельзя сформировать FB2 без названия книги")
    if not book.chapters:
        raise ConversionError("В книге нет частей для FB2")
    chapters = [
        replace(chapter, blocks=_apply_block_overrides(chapter.blocks, warnings))
        for chapter in book.chapters
    ]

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
    for part, chapter in enumerate(chapters, 1):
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

        if _has_section_anchors(chapter.blocks):
            anchored_blocks: list[Block] = []
            if date_text:
                anchored_blocks.append(Paragraph([Text(date_text)]))
            anchored_blocks.extend(chapter.blocks)
            anchored_node = _build_anchored_node(
                anchored_blocks, heading=None, level=1
            )
            _render_node_content(section, anchored_node)
            continue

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
        root, _collect_binaries([chapter.blocks for chapter in chapters])
    )

    return _serialize_fb2(root)
