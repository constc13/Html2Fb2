"""Minimal CommonMark/GFM markdown to HTML converter for GitHub README files."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape as _html_escape, unescape as _html_unescape
from urllib.parse import unquote

from html2fb2.text import _normalize_space


_MD_ESCAPABLE = set(r"\`*_{}[]()#+-.!~|<>")
_MD_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_ATX_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_MD_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_MD_HR_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_MD_LIST_RE = re.compile(r"^([ \t]*)([-+*]|\d+[.)])[ \t]+(.*)$")

_GITHUB_ANCHOR_PREFIX = "gh-"
_MD_ANCHOR_ATTR = "data-html2fb2-anchor"
_MD_INTERNAL_LINK_ATTR = "data-html2fb2-internal"


def _md_plain_text(text: str) -> str:
    value = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    value = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[`*_~]", "", value)
    return _normalize_space(value)


def _md_heading_slug_text(text: str) -> str:
    """Return visible heading text without image alt text or inline markup."""
    rendered = _md_inline(
        text, lambda kind, _href: "#" if kind == "image" else None
    )
    value = re.sub(r"<[^>]*>", "", rendered)
    return _normalize_space(_html_unescape(value))


def _github_heading_slug(text: str) -> str:
    """Return a deterministic GitHub-style heading slug."""
    value = _md_heading_slug_text(text).lower()
    chars: list[str] = []
    for char in value:
        if char in "-_" or char.isspace():
            chars.append("-" if char.isspace() else char)
            continue
        if unicodedata.category(char)[0] in ("L", "N", "M"):
            chars.append(char)
    slug = "".join(chars)
    return slug or "section"


class _HeadingSlugger:
    def __init__(self) -> None:
        self._used: set[str] = set()

    def slug(self, text: str) -> str:
        base = _github_heading_slug(text)
        candidate = base
        suffix = 0
        while candidate in self._used:
            suffix += 1
            candidate = f"{base}-{suffix}"
        self._used.add(candidate)
        return candidate


def _md_fragment_key(href: str) -> str | None:
    value = href.strip()
    if len(value) < 2 or not value.startswith("#"):
        return None
    return unquote(value[1:])


def _md_heading_html(
    level: int, content_html: str, anchor_id: str, targeted: bool
) -> str:
    attrs = (
        f' {_MD_ANCHOR_ATTR}="{_html_escape(anchor_id)}"'
        if targeted
        else ""
    )
    return f"<h{level}{attrs}>{content_html}</h{level}>"


def _md_has_visible_heading_text(text: str) -> bool:
    value = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    value = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[`*_~]", "", value)
    return bool(_normalize_space(value))


def _md_find_closing(text: str, start: int, marker: str) -> int:
    index = start
    while True:
        found = text.find(marker, index)
        if found == -1:
            return -1
        if found > 0 and text[found - 1] == "\\":
            index = found + len(marker)
            continue
        if found > start and text[found - 1].isspace():
            index = found + len(marker)
            continue
        return found


def _md_parse_bracket_link(
    text: str, start: int
) -> tuple[str, str, str, int] | None:
    if start >= len(text) or text[start] != "[":
        return None
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                break
        index += 1
    if depth != 0 or index >= len(text) or index + 1 >= len(text):
        return None
    if text[index + 1] != "(":
        return None
    label = text[start + 1 : index]
    dest_start = index + 2
    depth = 1
    cursor = dest_start
    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                break
        cursor += 1
    if depth != 0 or cursor >= len(text):
        return None
    spec = text[dest_start:cursor].strip()
    title = ""
    if spec.startswith("<"):
        close = spec.find(">")
        if close == -1:
            return None
        dest = spec[1:close]
        rest = spec[close + 1 :].strip()
    else:
        match = re.match(r"^(\S+)(?:\s+(.*))?$", spec)
        if match is None:
            return None
        dest = match.group(1)
        rest = (match.group(2) or "").strip()
    if rest:
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in "\"'":
            title = rest[1:-1]
        elif len(rest) >= 2 and rest[0] == "(" and rest[-1] == ")":
            title = rest[1:-1]
    return label, dest, title, cursor + 1


def _md_inline(text: str, resolver: Callable[[str, str], str | None]) -> str:
    result: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length and text[index + 1] in _MD_ESCAPABLE:
            result.append(_html_escape(text[index + 1]))
            index += 2
            continue
        if char == "`":
            run = 1
            while index + run < length and text[index + run] == "`":
                run += 1
            fence = "`" * run
            end = text.find(fence, index + run)
            if end != -1:
                code = text[index + run : end]
                if code.startswith(" ") and code.endswith(" ") and code.strip():
                    code = code[1:-1]
                result.append(f"<code>{_html_escape(code)}</code>")
                index = end + run
                continue
            result.append(_html_escape(fence))
            index += run
            continue
        if char == "!" and index + 1 < length and text[index + 1] == "[":
            parsed = _md_parse_bracket_link(text, index + 1)
            if parsed is not None:
                label, dest, title, end = parsed
                alt = _md_plain_text(label)
                resolved = resolver("image", dest)
                if resolved:
                    attrs = f'src="{_html_escape(resolved)}" alt="{_html_escape(alt)}"'
                    if title:
                        attrs += f' title="{_html_escape(title)}"'
                    result.append(f"<img {attrs}/>")
                elif alt:
                    result.append(_html_escape(alt))
                index = end
                continue
        if char == "[":
            parsed = _md_parse_bracket_link(text, index)
            if parsed is not None:
                label, dest, _title, end = parsed
                label_html = _md_inline(
                    label,
                    lambda kind, href: (
                        resolver("image", href) if kind == "image" else None
                    ),
                )
                resolved = resolver("link", dest)
                if resolved:
                    internal = (
                        f' {_MD_INTERNAL_LINK_ATTR}="1"'
                        if resolved.startswith("#")
                        else ""
                    )
                    result.append(
                        f'<a href="{_html_escape(resolved)}"{internal}>'
                        f"{label_html}</a>"
                    )
                else:
                    result.append(label_html)
                index = end
                continue
        if char == "<":
            match = re.match(r"<((?:https?://|mailto:)[^<>\s]+)>", text[index:])
            if match is not None:
                url = match.group(1)
                resolved = resolver("link", url)
                if resolved:
                    result.append(
                        f'<a href="{_html_escape(resolved)}">{_html_escape(url)}</a>'
                    )
                else:
                    result.append(_html_escape(url))
                index += match.end()
                continue
            result.append("&lt;")
            index += 1
            continue
        if char in "*_":
            marker = char * 2 if text.startswith(char * 2, index) else char
            if char == "_" and index > 0 and text[index - 1].isalnum():
                result.append(_html_escape(marker))
                index += len(marker)
                continue
            if index + len(marker) < length and text[index + len(marker)].isspace():
                result.append(_html_escape(marker))
                index += len(marker)
                continue
            end = _md_find_closing(text, index + len(marker), marker)
            if end != -1 and end > index + len(marker):
                inner = _md_inline(text[index + len(marker) : end], resolver)
                tag = "strong" if len(marker) == 2 else "em"
                result.append(f"<{tag}>{inner}</{tag}>")
                index = end + len(marker)
                continue
            result.append(_html_escape(marker))
            index += len(marker)
            continue
        if char == "~" and text.startswith("~~", index):
            end = text.find("~~", index + 2)
            if end != -1 and end > index + 2:
                inner = _md_inline(text[index + 2 : end], resolver)
                result.append(f"<s>{inner}</s>")
                index = end + 2
                continue
        if char in "!~":
            result.append(_html_escape(char))
            index += 1
            continue
        plain_end = index + 1
        while plain_end < length and text[plain_end] not in "\\`![*_~<":
            plain_end += 1
        result.append(_html_escape(text[index:plain_end]))
        index = plain_end
    return "".join(result)


def _md_indent(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _md_dedent(line: str, width: int) -> str:
    expanded = line.expandtabs(4)
    removed = 0
    while removed < width and expanded.startswith(" "):
        expanded = expanded[1:]
        removed += 1
    return expanded


def _md_list_match(line: str) -> re.Match[str] | None:
    return _MD_LIST_RE.match(line)


def _md_split_table_row(line: str) -> list[str]:
    value = line.strip()
    if value.startswith("|"):
        value = value[1:]
    if value.endswith("|") and not value.endswith("\\|"):
        value = value[:-1]
    cells: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value) and value[index + 1] == "|":
            current.append("|")
            index += 2
            continue
        if char == "|":
            cells.append("".join(current).strip())
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    cells.append("".join(current).strip())
    return cells


def _md_is_table_separator(line: str) -> bool:
    if "|" not in line:
        return False
    cells = _md_split_table_row(line)
    if not cells:
        return False
    return all(re.fullmatch(r":?-{1,}:?", cell.strip()) for cell in cells)


@dataclass(slots=True)
class _MarkdownContext:
    resolver: Callable[[str, str], str | None]
    seen_h1: bool = False
    title: str = ""
    slugger: _HeadingSlugger = field(default_factory=_HeadingSlugger)
    anchor_prefix: str = _GITHUB_ANCHOR_PREFIX
    collected_headings: list[tuple[int, str, bool]] | None = None
    anchor_targets: frozenset[str] = frozenset()


def _md_heading(
    level: int, content: str, ctx: _MarkdownContext
) -> tuple[int, str, str, bool]:
    if level == 1:
        if not ctx.seen_h1:
            ctx.seen_h1 = True
            ctx.title = _md_plain_text(content)
            rendered_level = 1
        else:
            rendered_level = 2
    else:
        rendered_level = level
    slug = ctx.slugger.slug(content)
    anchor_id = f"{ctx.anchor_prefix}{slug}"
    if ctx.collected_headings is not None:
        ctx.collected_headings.append(
            (rendered_level, slug, _md_has_visible_heading_text(content))
        )
    targeted = anchor_id in ctx.anchor_targets
    content_html = _md_inline(content, ctx.resolver)
    return rendered_level, content_html, anchor_id, targeted


def _md_starts_block(lines: list[str], index: int) -> bool:
    line = lines[index]
    if _MD_FENCE_RE.match(line) or _MD_ATX_RE.match(line) or _MD_HR_RE.match(line):
        return True
    if _MD_QUOTE_RE.match(line) or _md_list_match(line):
        return True
    if "|" in line and index + 1 < len(lines) and _md_is_table_separator(lines[index + 1]):
        return True
    return False


def _md_render_paragraph(lines: list[str], ctx: _MarkdownContext) -> str:
    parts: list[str] = []
    for index, raw in enumerate(lines):
        hard = raw.endswith("  ") or raw.endswith("\\")
        if raw.endswith("  "):
            content = raw[:-2].rstrip()
        elif raw.endswith("\\"):
            content = raw[:-1].rstrip()
        else:
            content = raw.strip()
        parts.append(_md_inline(content, ctx.resolver))
        if hard and index < len(lines) - 1:
            parts.append("<br/>")
        elif index < len(lines) - 1:
            parts.append(" ")
    return "".join(parts)


def _md_render_table(
    lines: list[str], index: int, ctx: _MarkdownContext
) -> tuple[str, int]:
    header = _md_split_table_row(lines[index])
    separator = _md_split_table_row(lines[index + 1])
    aligns: list[str | None] = []
    for cell in separator:
        cell = cell.strip()
        if cell.startswith(":") and cell.endswith(":"):
            aligns.append("center")
        elif cell.endswith(":"):
            aligns.append("right")
        elif cell.startswith(":"):
            aligns.append("left")
        else:
            aligns.append(None)
    index += 2
    rows: list[list[str]] = []
    while index < len(lines):
        line = lines[index]
        if not line.strip() or "|" not in line:
            break
        if _MD_FENCE_RE.match(line) or _MD_ATX_RE.match(line):
            break
        rows.append(_md_split_table_row(line))
        index += 1

    def cell_html(tag: str, text: str, column: int) -> str:
        align = aligns[column] if column < len(aligns) else None
        attr = f' align="{align}"' if align else ""
        return f"<{tag}{attr}>{_md_inline(text, ctx.resolver)}</{tag}>"

    html = ["<table><tr>"]
    for column, text in enumerate(header):
        html.append(cell_html("th", text, column))
    html.append("</tr>")
    for row in rows:
        html.append("<tr>")
        for column, text in enumerate(row):
            html.append(cell_html("td", text, column))
        html.append("</tr>")
    html.append("</table>")
    return "".join(html), index


def _md_render_list(
    lines: list[str], start: int, ctx: _MarkdownContext
) -> tuple[str, int]:
    first = _md_list_match(lines[start])
    assert first is not None
    base_indent = _md_indent(lines[start])
    ordered = first.group(2)[0].isdigit()
    if ordered:
        start_number = int(re.match(r"\d+", first.group(2)).group(0))  # type: ignore[union-attr]
    else:
        start_number = 1
    items: list[tuple[int, list[str]]] = []
    current_indent = base_indent
    current_lines: list[str] | None = None
    index = start
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            look = index + 1
            while look < len(lines) and not lines[look].strip():
                look += 1
            if look < len(lines):
                next_match = _md_list_match(lines[look])
                if (
                    next_match is not None
                    and _md_indent(lines[look]) >= base_indent
                ) or _md_indent(lines[look]) >= current_indent:
                    if current_lines is not None:
                        current_lines.append("")
                    index += 1
                    continue
            break
        match = _md_list_match(line)
        indent = _md_indent(line)
        if match is not None and indent == base_indent:
            if current_lines is not None:
                items.append((current_indent, current_lines))
            marker = match.group(2)
            current_indent = base_indent + len(marker) + 1
            current_lines = [match.group(3)]
            index += 1
            continue
        if match is not None and indent < base_indent:
            break
        if current_lines is None:
            break
        if match is not None and indent > base_indent:
            current_lines.append(line)
            index += 1
            continue
        if indent > base_indent:
            current_lines.append(_md_dedent(line, current_indent))
            index += 1
            continue
        break
    if current_lines is not None:
        items.append((current_indent, current_lines))

    tag = "ol" if ordered else "ul"
    start_attr = f' start="{start_number}"' if ordered and start_number != 1 else ""
    html = [f"<{tag}{start_attr}>"]
    for content_indent, item_lines in items:
        nested_parts: list[str] = []
        text_lines: list[str] = []
        item_index = 1
        while item_index < len(item_lines):
            line = item_lines[item_index]
            if _md_list_match(line) is not None:
                if text_lines:
                    nested_parts.append(
                        f"<p>{_md_render_paragraph(text_lines, ctx)}</p>"
                    )
                    text_lines = []
                nested_html, next_index = _md_render_list(item_lines, item_index, ctx)
                nested_parts.append(nested_html)
                item_index = next_index
                continue
            text_lines.append(line)
            item_index += 1
        if text_lines:
            text_html = _md_render_paragraph(
                [line for line in text_lines if line.strip()], ctx
            )
        else:
            text_html = ""
        first_html = _md_inline(item_lines[0], ctx.resolver)
        pieces = [first_html]
        if text_html:
            pieces.append(" ")
            pieces.append(text_html)
        html.append("<li>" + "".join(pieces) + "".join(nested_parts) + "</li>")
    html.append(f"</{tag}>")
    return "".join(html), index


def _md_render_blocks(lines: list[str], ctx: _MarkdownContext) -> str:
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = _MD_FENCE_RE.match(line)
        if fence is not None:
            marker = fence.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            info = fence.group(2).strip()
            index += 1
            code_lines: list[str] = []
            close_re = re.compile(
                rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$"
            )
            while index < len(lines):
                if close_re.match(lines[index]):
                    index += 1
                    break
                code_lines.append(lines[index])
                index += 1
            lang = info.split()[0] if info else ""
            cls = f' class="language-{_html_escape(lang)}"' if lang else ""
            code = _html_escape("\n".join(code_lines))
            blocks.append(f"<pre><code{cls}>{code}</code></pre>")
            continue
        atx = _MD_ATX_RE.match(line)
        if atx is not None:
            level = len(atx.group(1))
            rendered_level, content_html, anchor_id, targeted = _md_heading(
                level, atx.group(2), ctx
            )
            blocks.append(
                _md_heading_html(
                    rendered_level, content_html, anchor_id, targeted
                )
            )
            index += 1
            continue
        if (
            line.strip()
            and index + 1 < len(lines)
            and _MD_SETEXT_RE.match(lines[index + 1])
            and not _md_starts_block(lines, index)
            and "|" not in line
        ):
            marker = lines[index + 1].strip()[0]
            level = 1 if marker == "=" else 2
            rendered_level, content_html, anchor_id, targeted = _md_heading(
                level, line.strip(), ctx
            )
            blocks.append(
                _md_heading_html(
                    rendered_level, content_html, anchor_id, targeted
                )
            )
            index += 2
            continue
        if _MD_HR_RE.match(line):
            blocks.append("<hr/>")
            index += 1
            continue
        quote = _MD_QUOTE_RE.match(line)
        if quote is not None:
            inner: list[str] = []
            while index < len(lines):
                quoted = _MD_QUOTE_RE.match(lines[index])
                if quoted is not None:
                    inner.append(quoted.group(1))
                    index += 1
                    continue
                if (
                    not lines[index].strip()
                    and index + 1 < len(lines)
                    and _MD_QUOTE_RE.match(lines[index + 1])
                ):
                    inner.append("")
                    index += 1
                    continue
                break
            blocks.append(
                "<blockquote>"
                + _md_render_blocks(inner, ctx)
                + "</blockquote>"
            )
            continue
        if "|" in line and index + 1 < len(lines) and _md_is_table_separator(lines[index + 1]):
            html, index = _md_render_table(lines, index, ctx)
            blocks.append(html)
            continue
        if _md_list_match(line) is not None:
            html, index = _md_render_list(lines, index, ctx)
            blocks.append(html)
            continue
        paragraph: list[str] = []
        while index < len(lines):
            if not lines[index].strip():
                break
            if paragraph and _md_starts_block(lines, index):
                break
            if (
                paragraph
                and index + 1 < len(lines)
                and _MD_SETEXT_RE.match(lines[index + 1])
            ):
                break
            paragraph.append(lines[index])
            index += 1
        if paragraph:
            blocks.append(f"<p>{_md_render_paragraph(paragraph, ctx)}</p>")
    return "\n".join(blocks)


@dataclass(frozen=True, slots=True)
class _MarkdownAnalysis:
    anchor_prefix: str
    anchors: dict[str, str]
    target_anchors: frozenset[str]


def _analyze_markdown(
    markdown: str, *, anchor_prefix: str = _GITHUB_ANCHOR_PREFIX
) -> _MarkdownAnalysis:
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    requested: set[str] = set()

    def collect(kind: str, href: str) -> str | None:
        if kind == "link":
            fragment = _md_fragment_key(href)
            if fragment:
                requested.add(fragment)
        return None

    ctx = _MarkdownContext(
        resolver=collect,
        collected_headings=[],
        anchor_prefix=anchor_prefix,
    )
    _md_render_blocks(normalized.split("\n"), ctx)
    anchors: dict[str, str] = {}
    for rendered_level, slug, visible in ctx.collected_headings or []:
        if rendered_level == 1 or not visible:
            continue
        anchors.setdefault(slug, f"{anchor_prefix}{slug}")
    target_anchors = frozenset(
        anchor_id for slug, anchor_id in anchors.items() if slug in requested
    )
    return _MarkdownAnalysis(
        anchor_prefix=anchor_prefix,
        anchors=anchors,
        target_anchors=target_anchors,
    )


def _markdown_to_html(
    markdown: str,
    *,
    fallback_title: str,
    author: str,
    resolver: Callable[[str, str], str | None],
    analysis: _MarkdownAnalysis | None = None,
) -> tuple[str, str]:
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    if analysis is None:
        analysis = _analyze_markdown(normalized)
    ctx = _MarkdownContext(
        resolver=resolver,
        anchor_prefix=analysis.anchor_prefix,
        anchor_targets=analysis.target_anchors,
    )
    body = _md_render_blocks(normalized.split("\n"), ctx)
    title = ctx.title
    if not ctx.seen_h1 or not title:
        title = fallback_title
        body = f"<h1>{_html_escape(title)}</h1>\n{body}"
    html = (
        '<!DOCTYPE html>\n<html lang="ru"><head><meta charset="utf-8">'
        f'<meta property="og:title" content="{_html_escape(title)}">'
        f'<meta name="author" content="{_html_escape(author)}">'
        "</head><body><article>"
        f"{body}"
        "</article></body></html>"
    )
    return html, title
