"""HTML → FB2 conversion."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from urllib.parse import SplitResult, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from lxml import etree

from html2fb2 import __version__

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK_NS = "http://www.w3.org/1999/xlink"

NEUTRAL_AUTHOR = "Аноним"
DEFAULT_GENRE = "comp_programming"
DEFAULT_LANG = "ru"
DEFAULT_TIMEOUT = 30.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 html2fb2/0.1"
)

RU_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}
RU_MONTH_NAMES = {number: name for name, number in RU_MONTHS.items()}


class ConversionError(Exception):
    """Base error for all conversion failures."""


class SourceError(ConversionError):
    """The source (.url file, path, or URL) is invalid."""


class FetchError(ConversionError):
    """The remote page could not be downloaded."""


class ExtractionError(ConversionError):
    """The article content could not be extracted from HTML."""


class OutputError(ConversionError):
    """The FB2 file could not be written."""


# ---------------------------------------------------------------------------
# Source loading


_URL_USERINFO_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s?#]*@")


def _display_url(value: str) -> str:
    """Return a URL without credentials safe for messages and FB2 output."""
    return _URL_USERINFO_RE.sub(r"\1", value)


def _split_http_url(value: str) -> SplitResult | None:
    """Return parsed URL parts for a valid HTTP(S) URL, or None if invalid."""
    value = value.strip()
    if not value or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value
    ):
        return None
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    if not hostname:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    try:
        hostname.encode("idna")
        httpx.URL(value).host
    except (UnicodeError, ValueError, httpx.InvalidURL):
        return None
    return parts


def is_http_url(value: str) -> bool:
    """Return True if *value* is a valid absolute HTTP(S) URL."""
    return _split_http_url(value) is not None


def _decode_url_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp1251")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def read_url_file(path: str | Path) -> str:
    """Read the target URL from a Windows InternetShortcut (.url) file."""
    file_path = Path(path)
    if not file_path.exists():
        raise SourceError(f"Файл .url не найден: {file_path}")
    if not file_path.is_file():
        raise SourceError(f"Ожидался файл .url, но путь не является файлом: {file_path}")
    try:
        text = _decode_url_bytes(file_path.read_bytes())
    except (OSError, UnicodeDecodeError) as exc:
        raise SourceError(f"Не удалось прочитать файл {file_path}: {exc}") from exc

    section: str | None = None
    has_shortcut_section = False
    url_value: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line[0] in ";#":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            if section == "internetshortcut":
                has_shortcut_section = True
            continue
        if section == "internetshortcut" and "=" in line:
            key, value = line.split("=", 1)
            if key.strip().lower() == "url":
                url_value = value.strip()

    if not has_shortcut_section:
        raise SourceError(f"В файле {file_path} нет секции [InternetShortcut]")
    if not url_value:
        raise SourceError(f"В файле {file_path} не указан URL в секции [InternetShortcut]")
    if not is_http_url(url_value):
        scheme = ""
        try:
            scheme = urlsplit(url_value).scheme.lower()
        except ValueError:
            pass
        if scheme and scheme not in ("http", "https"):
            raise SourceError(
                f"В файле {file_path} указан неподдерживаемый URL (нужен http или https): "
                f"{_display_url(url_value)}"
            )
        raise SourceError(
            f"В файле {file_path} указан некорректный URL: {_display_url(url_value)}"
        )
    return url_value


def _fetch_html_document(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    client: httpx.Client | None = None,
) -> tuple[str, str]:
    """Download an HTML page and return (html, final_url)."""
    display_url = _display_url(url)
    if not is_http_url(url):
        raise SourceError(
            "Поддерживаются только корректные HTTP(S)-URL с валидным хостом и портом: "
            f"{display_url}"
        )

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru,en;q=0.8",
    }

    def request(http_client: httpx.Client) -> tuple[str, str]:
        try:
            response = http_client.get(
                url,
                headers=headers,
                timeout=timeout,
                follow_redirects=True,
            )
        except httpx.TimeoutException as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: превышен таймаут ({timeout:g} с)"
            ) from exc
        except httpx.InvalidURL as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        except (UnicodeError, ValueError) as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        except httpx.HTTPError as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: {_display_url(str(exc))}"
            ) from exc

        if not (200 <= response.status_code < 300):
            reason = f" {response.reason_phrase}" if response.reason_phrase else ""
            raise FetchError(
                f"Не удалось загрузить {display_url}: сервер вернул "
                f"HTTP {response.status_code}{reason}"
            )
        text = response.text
        if not text.strip():
            raise FetchError(f"Не удалось загрузить {display_url}: получен пустой HTML")
        final_url = _display_url(str(response.url)) if response.history else display_url
        return text, final_url

    if client is not None:
        return request(client)
    with httpx.Client(follow_redirects=True, timeout=timeout) as http_client:
        return request(http_client)


class _FetchedHtml(str):
    """Downloaded HTML text carrying the final URL after redirects."""

    final_url: str

    def __new__(cls, text: str, final_url: str) -> _FetchedHtml:
        instance = super().__new__(cls, text)
        instance.final_url = final_url
        return instance


def fetch_html(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    client: httpx.Client | None = None,
) -> str:
    """Download an HTML page with timeout and HTTP status checks."""
    text, final_url = _fetch_html_document(url, timeout=timeout, client=client)
    return _FetchedHtml(text, final_url)


def _fetch_html_with_final_url(
    url: str,
    *,
    timeout: float,
    client: httpx.Client | None,
) -> tuple[str, str]:
    """Fetch a URL through fetch_html, preserving redirects and test seams."""
    html = fetch_html(url, timeout=timeout, client=client)
    final_url = getattr(html, "final_url", None)
    if not isinstance(final_url, str):
        final_url = _display_url(url)
    return html, final_url


def _load_source_html(
    source: str,
    *,
    timeout: float,
    client: httpx.Client | None,
) -> tuple[str, str]:
    """Return (html, source_url) for a URL, .url file, or local HTML file."""
    raw_source = source.strip()
    if not raw_source:
        raise SourceError("Не указан источник: ожидается .url-файл или HTTP(S)-URL")

    if "://" in raw_source and not re.match(r"^[A-Za-z]:[\\/]", raw_source):
        if not is_http_url(raw_source):
            raise SourceError(
                "Поддерживаются только корректные HTTP(S)-URL с валидным хостом и портом: "
                f"{_display_url(raw_source)}"
            )
        return _fetch_html_with_final_url(raw_source, timeout=timeout, client=client)

    path = Path(raw_source)
    suffix = path.suffix.lower()
    if path.exists():
        if not path.is_file():
            raise SourceError(f"Источник не является файлом: {path}")
        if suffix == ".url":
            url = read_url_file(path)
            return _fetch_html_with_final_url(url, timeout=timeout, client=client)
        if suffix in (".html", ".htm"):
            try:
                html = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                raise SourceError(f"Не удалось прочитать HTML-файл {path}: {exc}") from exc
            return html, path.resolve().as_uri()
        raise SourceError(
            f"Неподдерживаемый источник {path}: ожидается .url-файл, HTML-файл или HTTP(S)-URL"
        )

    if suffix == ".url" or "/" in raw_source or "\\" in raw_source or re.match(r"^[A-Za-z]:", raw_source):
        raise SourceError(f"Файл не найден: {path}")
    raise SourceError(
        f"Некорректный источник {_display_url(raw_source)!r}: "
        "ожидается путь к .url-файлу или HTTP(S)-URL"
    )


# ---------------------------------------------------------------------------
# Extracted article model


@dataclass(slots=True)
class Text:
    text: str


@dataclass(slots=True)
class Strong:
    children: list[Inline]


@dataclass(slots=True)
class Emphasis:
    children: list[Inline]


@dataclass(slots=True)
class Strike:
    children: list[Inline]


@dataclass(slots=True)
class InlineCode:
    children: list[Inline]


@dataclass(slots=True)
class Link:
    href: str
    children: list[Inline]


@dataclass(slots=True)
class Sub:
    children: list[Inline]


@dataclass(slots=True)
class Sup:
    children: list[Inline]


Inline = Text | Strong | Emphasis | Strike | InlineCode | Link | Sub | Sup
_INLINE_WRAPPERS = (Strong, Emphasis, Strike, InlineCode, Link, Sub, Sup)


@dataclass(slots=True)
class Paragraph:
    inlines: list[Inline]


@dataclass(slots=True)
class Subtitle:
    inlines: list[Inline]


@dataclass(slots=True)
class SectionHeading:
    text: str


@dataclass(slots=True)
class CodeBlock:
    text: str


@dataclass(slots=True)
class ListItem:
    inlines: list[Inline]
    children: list[ListBlock] = field(default_factory=list)


@dataclass(slots=True)
class ListBlock:
    ordered: bool
    start: int
    items: list[ListItem]


@dataclass(slots=True)
class TableCell:
    header: bool
    inlines: list[Inline]
    colspan: int = 1
    rowspan: int = 1
    align: str | None = None


@dataclass(slots=True)
class TableRow:
    cells: list[TableCell]


@dataclass(slots=True)
class TableBlock:
    rows: list[TableRow]


Block = Paragraph | Subtitle | SectionHeading | CodeBlock | ListBlock | TableBlock


@dataclass(frozen=True, slots=True)
class ChapterLink:
    part: int
    title: str
    url: str
    blog: str
    article_id: str


@dataclass(slots=True)
class Article:
    title: str
    author: str
    published: date | None
    published_text: str
    lang: str
    genre: str
    source_url: str
    annotation: str | None
    blocks: list[Block]
    chapters: list[ChapterLink] = field(default_factory=list)


@dataclass(slots=True)
class Book:
    title: str
    authors: list[str]
    lang: str
    genre: str
    source_url: str
    chapters: list[Article]


# ---------------------------------------------------------------------------
# Date and text helpers


_RU_DATE_RE = re.compile(
    r"(\d{1,2})\s+(" + "|".join(RU_MONTHS) + r")\s+(\d{4})",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DOT_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")


def _parse_date_text(text: str) -> date | None:
    if not text:
        return None
    match = _ISO_DATE_RE.search(text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            pass
    match = _RU_DATE_RE.search(text)
    if match:
        try:
            return date(
                int(match.group(3)),
                RU_MONTHS[match.group(2).lower()],
                int(match.group(1)),
            )
        except ValueError:
            pass
    match = _DOT_DATE_RE.search(text)
    if match:
        try:
            return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
        except ValueError:
            pass
    return None


def _russian_date_text(value: date) -> str:
    return f"{value.day} {RU_MONTH_NAMES[value.month]} {value.year}"


def _normalize_space(text: str) -> str:
    return " ".join(text.split())


def _element_text(element: Tag | BeautifulSoup) -> str:
    parts: list[str] = []
    for string in element.find_all(string=True):
        if isinstance(string, Comment):
            continue
        parts.append(str(string))
    return _normalize_space("".join(parts))


def _element_raw_text(element: Tag) -> str:
    parts: list[str] = []
    for string in element.find_all(string=True):
        if isinstance(string, Comment):
            continue
        parts.append(str(string))
    return "".join(parts)


def _normalize_author(name: str) -> str:
    name = _normalize_space(name)
    name = re.sub(r"^(?:автор|author|by)\b\s*[:\-–—]?\s*", "", name, flags=re.IGNORECASE)
    name = name.strip()
    if name and name == name.lower():
        name = name.title()
    return name


def _clean_published_text(text: str) -> str:
    text = _normalize_space(text)
    text = re.sub(
        r"^(?:опубликовано|дата публикации|published)\b\s*[:\-–—]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return text.strip()


# ---------------------------------------------------------------------------
# HTML → block model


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


def _inline_from_tag(tag: Tag, *, base_url: str, allow_links: bool) -> list[Inline]:
    name = (tag.name or "").lower()
    if name in _SKIP_INLINE_TAGS:
        return []
    if name == "br":
        return [Text(" ")]
    if name in ("strong", "b"):
        children = _extract_inlines(tag, base_url=base_url, allow_links=allow_links)
        return [Strong(children)] if children else []
    if name in ("em", "i"):
        children = _extract_inlines(tag, base_url=base_url, allow_links=allow_links)
        return [Emphasis(children)] if children else []
    if name in ("s", "del", "strike"):
        children = _extract_inlines(tag, base_url=base_url, allow_links=allow_links)
        return [Strike(children)] if children else []
    if name in ("code", "kbd", "samp", "tt"):
        children = _extract_inlines(tag, base_url=base_url, allow_links=allow_links)
        return [InlineCode(children)] if children else []
    if name == "sub":
        children = _extract_inlines(tag, base_url=base_url, allow_links=allow_links)
        return [Sub(children)] if children else []
    if name == "sup":
        children = _extract_inlines(tag, base_url=base_url, allow_links=allow_links)
        return [Sup(children)] if children else []
    if name == "a":
        href = (tag.get("href") or "").strip()
        if allow_links and href:
            resolved = _resolve_link(href, base_url)
            if resolved:
                children = _extract_inlines(tag, base_url=base_url, allow_links=False)
                if children:
                    return [Link(resolved, children)]
                return []
        return _extract_inlines(tag, base_url=base_url, allow_links=False)
    return _extract_inlines(tag, base_url=base_url, allow_links=allow_links)


def _extract_inlines(node: Tag, *, base_url: str, allow_links: bool = True) -> list[Inline]:
    result: list[Inline] = []
    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            if str(child):
                _append_text(result, str(child))
            continue
        if isinstance(child, Tag):
            result.extend(_inline_from_tag(child, base_url=base_url, allow_links=allow_links))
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


def _extract_list(tag: Tag, *, base_url: str) -> ListBlock:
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
                nested_block = _extract_list(child, base_url=base_url)
                if nested_block.items:
                    nested.append(nested_block)
            elif name in _SKIP_INLINE_TAGS:
                continue
            elif name in ("p", "div") and _has_block_children(child):
                sub_inlines = _extract_inlines(child, base_url=base_url, allow_links=True)
                if sub_inlines:
                    if inlines:
                        _append_text(inlines, " ")
                    inlines.extend(sub_inlines)
            else:
                inlines.extend(_inline_from_tag(child, base_url=base_url, allow_links=True))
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
    return min(value, TABLE_MAX_SPAN)


def _extract_table(table: Tag, *, base_url: str) -> TableBlock | None:
    rows: list[TableRow] = []
    for row in table.find_all("tr"):
        if row.find_parent("table") is not table:
            continue
        cells: list[TableCell] = []
        for cell in row.find_all(["th", "td"], recursive=False):
            inlines = _normalize_inlines(
                _extract_inlines(cell, base_url=base_url, allow_links=True)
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
    container: Tag, *, base_url: str, include_h1: bool = False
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
        if name in _SKIP_TAGS:
            continue
        if name == "h1":
            flush_inline()
            if include_h1:
                heading = _element_text(child)
                if heading:
                    blocks.append(SectionHeading(heading))
            continue
        if name == "h2":
            flush_inline()
            heading = _element_text(child)
            if heading:
                blocks.append(SectionHeading(heading))
            continue
        if name in ("h3", "h4", "h5", "h6"):
            flush_inline()
            inlines = _normalize_inlines(
                _extract_inlines(child, base_url=base_url, allow_links=True)
            )
            if inlines:
                blocks.append(Subtitle(inlines))
            continue
        if name == "p":
            flush_inline()
            if _has_block_children(child):
                blocks.extend(
                    _walk_blocks(child, base_url=base_url, include_h1=include_h1)
                )
                continue
            inlines = _normalize_inlines(
                _extract_inlines(child, base_url=base_url, allow_links=True)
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
            list_block = _extract_list(child, base_url=base_url)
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
            table_block = _extract_table(child, base_url=base_url)
            if table_block is not None:
                blocks.append(table_block)
            continue
        if name == "blockquote":
            flush_inline()
            blocks.extend(
                _walk_blocks(child, base_url=base_url, include_h1=include_h1)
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
                    _walk_blocks(child, base_url=base_url, include_h1=include_h1)
                )
            else:
                inlines = _normalize_inlines(
                    _extract_inlines(child, base_url=base_url, allow_links=True)
                )
                if inlines:
                    blocks.append(Paragraph(inlines))
            continue
        inline_buffer.extend(_inline_from_tag(child, base_url=base_url, allow_links=True))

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
    return DEFAULT_LANG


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
    soup: BeautifulSoup, body: Tag, source_url: str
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

    blocks = _walk_blocks(body, base_url=base_url, include_h1=True)
    if not any(not isinstance(block, SectionHeading) for block in blocks):
        raise ExtractionError("В найденном контейнере статьи нет текстового содержимого")
    chapters = _extract_habr_chapter_links(body, base_url)

    return Article(
        title=title,
        author=author,
        published=published,
        published_text=published_text,
        lang=_detect_language(soup),
        genre=DEFAULT_GENRE,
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
        elif isinstance(node, Link):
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
    remains. Other text, including unmatched bracket combinations, stays
    intact.
    """
    resolved: list[Inline | _RemovedLink] = []
    for node in nodes:
        if node is _REMOVED_LINK:
            resolved.append(_REMOVED_LINK)
        elif isinstance(node, Text):
            resolved.append(Text(node.text))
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
        if (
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


def _build_book(
    source_article: Article,
    *,
    client: httpx.Client | None,
    timeout: float,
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
        chapter = extract_article(html, final_url)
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
        authors.append(NEUTRAL_AUTHOR)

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
        lang=first.lang or DEFAULT_LANG,
        genre=first.genre or DEFAULT_GENRE,
        source_url=source_url,
        chapters=chapters,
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


def _extract_generic_article(soup: BeautifulSoup, root: Tag, source_url: str) -> Article:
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

    blocks = _walk_blocks(root, base_url=base_url)
    if not any(not isinstance(block, SectionHeading) for block in blocks):
        raise ExtractionError("В найденном контейнере статьи нет текстового содержимого")

    return Article(
        title=title,
        author=author,
        published=published,
        published_text=published_text,
        lang=lang,
        genre=DEFAULT_GENRE,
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
        genre=DEFAULT_GENRE,
        source_url=base_url,
        annotation=annotation,
        blocks=blocks,
    )


def extract_article(html: str, source_url: str) -> Article:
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
        return _extract_habr_article(soup, habr_body, source_url)

    if _find_tilda_records(soup) is not None:
        return _extract_tilda_article(soup, source_url)

    root = _find_semantic_root(soup)
    if root is not None:
        return _extract_generic_article(soup, root, source_url)

    raise ExtractionError(
        "Не удалось найти основной контент статьи: нет семантического контейнера article/main"
    )


# ---------------------------------------------------------------------------
# FB2 rendering


def _qn(tag: str) -> str:
    return f"{{{FB2_NS}}}{tag}"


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
            link.set(f"{{{XLINK_NS}}}href", node.href)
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
        etree.SubElement(author_element, _qn("nickname")).text = parts[0] if parts else NEUTRAL_AUTHOR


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


def _inline_plain_text(inlines: list[Inline]) -> str:
    parts: list[str] = []
    for node in inlines:
        if isinstance(node, Text):
            parts.append(node.text)
        elif isinstance(node, _INLINE_WRAPPERS):
            parts.append(_inline_plain_text(node.children))
    return _normalize_space("".join(parts))


def _text_width(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


_TABLE_PAD_CHAR = "\u00b7"


def _pad_text(text: str, width: int) -> str:
    padding = max(0, width - _text_width(text))
    return text + _TABLE_PAD_CHAR * padding


TABLE_MAX_WIDTH = 92
TABLE_MAX_SPAN = 100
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
    available = max(column_count, TABLE_MAX_WIDTH - separator_width)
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


def _render_block(parent: etree._Element, block: Block) -> None:
    if isinstance(block, Paragraph):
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

    root = etree.Element(_qn("FictionBook"), nsmap={None: FB2_NS, "xlink": XLINK_NS})

    description = etree.SubElement(root, _qn("description"))
    title_info = etree.SubElement(description, _qn("title-info"))
    etree.SubElement(title_info, _qn("genre")).text = article.genre or DEFAULT_GENRE
    _add_author(title_info, article.author.strip() or NEUTRAL_AUTHOR)
    etree.SubElement(title_info, _qn("book-title")).text = article.title
    if article.annotation:
        annotation = etree.SubElement(title_info, _qn("annotation"))
        etree.SubElement(annotation, _qn("p")).text = article.annotation
    if article.published is not None:
        title_date = etree.SubElement(title_info, _qn("date"))
        title_date.set("value", article.published.isoformat())
        title_date.text = article.published_text or _russian_date_text(article.published)
    etree.SubElement(title_info, _qn("lang")).text = article.lang or DEFAULT_LANG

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

    return _serialize_fb2(root)


def render_book_fb2(book: Book, *, document_date: date | None = None) -> str:
    """Render an extracted multi-part book as an FB2 2.1 XML string."""
    if not book.title.strip():
        raise ConversionError("Нельзя сформировать FB2 без названия книги")
    if not book.chapters:
        raise ConversionError("В книге нет частей для FB2")

    root = etree.Element(_qn("FictionBook"), nsmap={None: FB2_NS, "xlink": XLINK_NS})

    description = etree.SubElement(root, _qn("description"))
    title_info = etree.SubElement(description, _qn("title-info"))
    etree.SubElement(title_info, _qn("genre")).text = book.genre or DEFAULT_GENRE
    authors = [author.strip() for author in book.authors if author.strip()]
    if not authors:
        authors = [NEUTRAL_AUTHOR]
    for author in authors:
        author_element = etree.SubElement(title_info, _qn("author"))
        etree.SubElement(author_element, _qn("nickname")).text = author
    etree.SubElement(title_info, _qn("book-title")).text = book.title
    etree.SubElement(title_info, _qn("lang")).text = book.lang or DEFAULT_LANG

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

    return _serialize_fb2(root)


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


def html_to_fb2(
    source: str | Path,
    *,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Convert a page at *source* (.url path, URL, or local HTML) into FB2 XML.

    A Habr page that links a confirmed multi-part series is assembled into a
    single book; otherwise the page is rendered as one article.
    """
    html, source_url = _load_source_html(str(source), timeout=timeout, client=client)
    article = extract_article(html, source_url)
    if article.chapters:
        book = _build_book(article, client=client, timeout=timeout)
        return render_book_fb2(book)
    return render_fb2(article)


def save_fb2(
    source: str | Path,
    output: str | Path | None = None,
    *,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    out_dir: str | Path = "Out",
) -> Path:
    """Convert *source*, atomically save the FB2 file, and return its path."""
    source_text = str(source).strip()
    output_path = resolve_output_path(source_text, output, out_dir=out_dir)
    xml = html_to_fb2(source_text, client=client, timeout=timeout)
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
