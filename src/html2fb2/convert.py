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

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK_NS = "http://www.w3.org/1999/xlink"

NEUTRAL_AUTHOR = "Аноним"
DEFAULT_GENRE = "comp_programming"
DEFAULT_LANG = "ru"
DEFAULT_TIMEOUT = 30.0
CRAWL_MAX_DEPTH = 2
CRAWL_MAX_DOCUMENTS = 30
CRAWL_MIN_DELAY = 1.0
CRAWL_MAX_PAGE_BYTES = 5 * 1024 * 1024
CRAWL_MAX_TOTAL_BYTES = 50 * 1024 * 1024
CRAWL_MAX_REDIRECTS = 5
GITHUB_API_MAX_METADATA_BYTES = 1024 * 1024
IMAGE_MAX_COUNT = 50
IMAGE_MAX_BYTES = 3 * 1024 * 1024
IMAGE_MAX_TOTAL_BYTES = 30 * 1024 * 1024
# External CDN hosts are skipped unless explicitly listed here or passed
# with --image-host.
IMAGE_EXTERNAL_ALLOWLIST: frozenset[str] = frozenset()
IMAGE_ALLOWED_TYPES = frozenset({"image/jpeg", "image/png", "image/gif"})
IMAGE_GENERIC_MIME_TYPES = frozenset(
    {
        "",
        "application/octet-stream",
        "binary/octet-stream",
        "application/binary",
        "application/x-octet-stream",
    }
)
IMAGE_HOSTS_BY_SITE = {
    "habr": frozenset(
        {
            "habr.com",
            "www.habr.com",
            "habrastorage.org",
            "*.habrastorage.org",
            "i.habr.com",
        }
    ),
    "github": frozenset({"raw.githubusercontent.com", "github.com", "www.github.com"}),
}
HABR_PAGE_HOSTS = frozenset({"habr.com", "www.habr.com"})
GITHUB_PAGE_HOSTS = IMAGE_HOSTS_BY_SITE["github"]
GITHUB_API_HOSTS = frozenset({"api.github.com"})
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


class CrawlLimitError(ConversionError):
    """A crawl limit (documents or bytes) was exceeded."""


class _CrossHostRedirectError(FetchError):
    """A crawl request was redirected outside the allowed host set."""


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
class Image:
    src: str
    alt: str = ""
    caption: str = ""
    data: bytes | None = None
    content_type: str | None = None


@dataclass(slots=True)
class Sub:
    children: list[Inline]


@dataclass(slots=True)
class Sup:
    children: list[Inline]


Inline = Text | Strong | Emphasis | Strike | InlineCode | Link | Sub | Sup | Image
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


Block = Paragraph | Subtitle | SectionHeading | CodeBlock | ListBlock | TableBlock | Image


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
    return min(value, TABLE_MAX_SPAN)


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


# ---------------------------------------------------------------------------
# FB2 rendering


def _qn(tag: str) -> str:
    return f"{{{FB2_NS}}}{tag}"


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
                image.set(f"{{{XLINK_NS}}}href", f"#{_image_binary_id(node)}")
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
        elif isinstance(node, Image):
            parts.append(node.alt or node.caption)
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


def _render_image_block(parent: etree._Element, image: Image) -> None:
    if image.data is not None and image.content_type:
        paragraph = etree.SubElement(parent, _qn("p"))
        element = etree.SubElement(paragraph, _qn("image"))
        element.set(f"{{{XLINK_NS}}}href", f"#{_image_binary_id(image)}")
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
    _append_binaries(root, _collect_binaries([article.blocks]))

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
    _append_binaries(
        root, _collect_binaries([chapter.blocks for chapter in book.chapters])
    )

    return _serialize_fb2(root)


# ---------------------------------------------------------------------------
# Markdown to HTML (minimal CommonMark/GFM subset for GitHub README files)


_MD_ESCAPABLE = set(r"\`*_{}[]()#+-.!~|<>")
_MD_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_ATX_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_MD_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_MD_HR_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_MD_LIST_RE = re.compile(r"^([ \t]*)([-+*]|\d+[.)])[ \t]+(.*)$")


def _md_plain_text(text: str) -> str:
    value = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    value = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[`*_~]", "", value)
    return _normalize_space(value)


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
                    result.append(
                        f'<a href="{_html_escape(resolved)}">{label_html}</a>'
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


def _md_heading(
    level: int, content: str, ctx: _MarkdownContext
) -> tuple[int, str]:
    if level == 1:
        if not ctx.seen_h1:
            ctx.seen_h1 = True
            ctx.title = _md_plain_text(content)
            rendered_level = 1
        else:
            rendered_level = 2
    else:
        rendered_level = level
    return rendered_level, _md_inline(content, ctx.resolver)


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
            rendered_level, content_html = _md_heading(level, atx.group(2), ctx)
            blocks.append(f"<h{rendered_level}>{content_html}</h{rendered_level}>")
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
            rendered_level, content_html = _md_heading(level, line.strip(), ctx)
            blocks.append(f"<h{rendered_level}>{content_html}</h{rendered_level}>")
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


def _markdown_to_html(
    markdown: str,
    *,
    fallback_title: str,
    author: str,
    resolver: Callable[[str, str], str | None],
) -> tuple[str, str]:
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    ctx = _MarkdownContext(resolver=resolver)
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


@contextmanager
def _use_client(
    client: httpx.Client | None, timeout: float
) -> Iterator[httpx.Client]:
    if client is not None:
        yield client
        return
    with httpx.Client(follow_redirects=True, timeout=timeout) as http_client:
        yield http_client


class _CrawlSession:
    """Sequential bounded page fetcher shared by Habr and GitHub crawls."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        timeout: float,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.client = client
        self.timeout = timeout
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request: dict[str, float] = {}
        self.total_bytes = 0

    def _now(self) -> float:
        return (self._monotonic or time.monotonic)()

    def _sleep_for(self, seconds: float) -> None:
        (self._sleep or time.sleep)(seconds)

    def _wait_for_host(self, url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        now = self._now()
        last = self._last_request.get(host)
        if last is not None:
            elapsed = now - last
            if elapsed < CRAWL_MIN_DELAY:
                self._sleep_for(CRAWL_MIN_DELAY - elapsed)
                now = self._now()
        self._last_request[host] = now

    @contextmanager
    def _stream_with_redirects(
        self,
        url: str,
        *,
        headers: dict[str, str],
        allowed_hosts: frozenset[str] | None,
        display_url: str,
    ) -> Iterator[httpx.Response]:
        current_url = url
        redirects = 0
        while True:
            if not is_http_url(current_url):
                raise FetchError(
                    "Поддерживаются только корректные HTTP(S)-URL: "
                    f"{_display_url(current_url)}"
                )
            host = (urlsplit(current_url).hostname or "").lower()
            if allowed_hosts is not None and not _host_allowed(
                host, allowed_hosts, allow_www=True
            ):
                if redirects == 0:
                    raise _CrossHostRedirectError(
                        f"Недопустимый хост {host or 'не указан'} для обхода: "
                        f"{display_url}"
                    )
                raise _CrossHostRedirectError(
                    f"Запрос {display_url} перенаправлен на неразрешённый "
                    f"домен {host or 'не указан'}"
                )
            self._wait_for_host(current_url)
            with self.client.stream(
                "GET",
                current_url,
                headers=headers,
                timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location or not location.strip():
                        raise FetchError(
                            f"Не удалось загрузить {display_url}: "
                            "редирект без заголовка Location"
                        )
                    if redirects >= CRAWL_MAX_REDIRECTS:
                        raise FetchError(
                            f"Не удалось загрузить {display_url}: "
                            "слишком много редиректов"
                        )
                    redirects += 1
                    # fetch_text only issues GET, so 303 needs no method change.
                    current_url = urljoin(current_url, location.strip())
                    continue
                yield response
                return

    def fetch_text(
        self,
        url: str,
        *,
        accept: str = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        optional: bool = False,
        allowed_hosts: frozenset[str] | None = None,
    ) -> tuple[str, str] | None:
        display_url = _display_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ru,en;q=0.8",
        }
        try:
            with self._stream_with_redirects(
                url,
                headers=headers,
                allowed_hosts=allowed_hosts,
                display_url=display_url,
            ) as response:
                status = response.status_code
                if status == 404 and optional:
                    return None
                if not (200 <= status < 300):
                    reason = f" {response.reason_phrase}" if response.reason_phrase else ""
                    raise FetchError(
                        f"Не удалось загрузить {display_url}: сервер вернул "
                        f"HTTP {status}{reason}"
                    )
                chunks: list[bytes] = []
                page_bytes = 0
                for chunk in response.iter_bytes():
                    page_bytes += len(chunk)
                    if page_bytes > CRAWL_MAX_PAGE_BYTES:
                        raise CrawlLimitError(
                            "Превышен лимит размера страницы "
                            f"({CRAWL_MAX_PAGE_BYTES // (1024 * 1024)} MiB): "
                            f"{display_url}"
                        )
                    self.total_bytes += len(chunk)
                    if self.total_bytes > CRAWL_MAX_TOTAL_BYTES:
                        raise CrawlLimitError(
                            "Превышен суммарный лимит HTML/Markdown-байтов обхода "
                            f"({CRAWL_MAX_TOTAL_BYTES // (1024 * 1024)} MiB)"
                        )
                    chunks.append(chunk)
                raw = b"".join(chunks)
                encoding = response.encoding
                try:
                    text = raw.decode(encoding) if encoding else _decode_url_bytes(raw)
                except (LookupError, UnicodeDecodeError):
                    text = _decode_url_bytes(raw)
                final_url = _display_url(str(response.url))
        except (CrawlLimitError, _CrossHostRedirectError):
            raise
        except httpx.TimeoutException as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: превышен таймаут "
                f"({self.timeout:g} с)"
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
        if not text.strip():
            raise FetchError(
                f"Не удалось загрузить {display_url}: получен пустой документ"
            )
        return text, final_url

    def fetch_bytes(
        self,
        url: str,
        *,
        accept: str,
        allowed_hosts: frozenset[str] | None,
        max_bytes: int,
    ) -> tuple[bytes, str]:
        display_url = _display_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ru,en;q=0.8",
        }
        try:
            with self._stream_with_redirects(
                url,
                headers=headers,
                allowed_hosts=allowed_hosts,
                display_url=display_url,
            ) as response:
                status = response.status_code
                if not (200 <= status < 300):
                    reason = f" {response.reason_phrase}" if response.reason_phrase else ""
                    raise FetchError(
                        f"Не удалось загрузить {display_url}: сервер вернул "
                        f"HTTP {status}{reason}"
                    )
                chunks: list[bytes] = []
                total = 0
                # API metadata has its own limit and is not counted in the
                # HTML/Markdown crawl byte budget.
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise FetchError(
                            "Превышен лимит метаданных GitHub API "
                            f"({max_bytes // (1024 * 1024)} MiB): {display_url}"
                        )
                    chunks.append(chunk)
                return b"".join(chunks), _display_url(str(response.url))
        except httpx.TimeoutException as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: превышен таймаут "
                f"({self.timeout:g} с)"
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
            allowed_hosts=GITHUB_PAGE_HOSTS,
        )
        if result is not None:
            return ref, "README.md", result[0]
    absence = f"Не удалось найти README.md в репозитории {repo.slug}"
    api_url = f"https://api.github.com/repos/{repo.owner}/{repo.repo}/readme"
    try:
        metadata_raw, _ = session.fetch_bytes(
            api_url,
            accept="application/vnd.github+json",
            allowed_hosts=GITHUB_API_HOSTS,
            max_bytes=GITHUB_API_MAX_METADATA_BYTES,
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
        allowed_hosts=GITHUB_PAGE_HOSTS,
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
        lang=DEFAULT_LANG,
        genre=DEFAULT_GENRE,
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
        authors.append(NEUTRAL_AUTHOR)
    first = chapters[0]
    return Book(
        title=title or first.title,
        authors=authors,
        lang=lang or first.lang or DEFAULT_LANG,
        genre=genre or first.genre or DEFAULT_GENRE,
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
                        allowed_hosts=GITHUB_PAGE_HOSTS,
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
            if depth >= CRAWL_MAX_DEPTH:
                continue
            for link in _iter_block_links(article.blocks):
                target_path = _parse_github_doc_link(link.href, repo, ref)
                if target_path is None or target_path in scheduled:
                    continue
                if len(scheduled) >= CRAWL_MAX_DOCUMENTS:
                    raise CrawlLimitError(
                        "Превышен лимит документов обхода "
                        f"({CRAWL_MAX_DOCUMENTS})"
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


_IMAGE_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}


def _sniff_image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _host_allowed(
    host: str, allowed_hosts: frozenset[str], *, allow_www: bool = False
) -> bool:
    normalized = host.lower()
    if not normalized:
        return False
    if normalized in allowed_hosts:
        return True
    if allow_www:
        if normalized.startswith("www.") and normalized[4:] in allowed_hosts:
            return True
        if f"www.{normalized}" in allowed_hosts:
            return True
    for entry in allowed_hosts:
        if entry.startswith("*."):
            suffix = entry[1:]
            if normalized.endswith(suffix) and len(normalized) > len(suffix):
                return True
    return False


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
        "User-Agent": USER_AGENT,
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
                content_type = _IMAGE_MIME_ALIASES.get(content_type, content_type)
                is_generic_mime = content_type in IMAGE_GENERIC_MIME_TYPES
                if not is_generic_mime and content_type not in IMAGE_ALLOWED_TYPES:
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
    hosts = set(IMAGE_EXTERNAL_ALLOWLIST)
    hosts.update(extra_hosts)
    if host in ("habr.com", "www.habr.com"):
        hosts.update(IMAGE_HOSTS_BY_SITE["habr"])
    elif host in ("github.com", "www.github.com", "raw.githubusercontent.com"):
        hosts.update(IMAGE_HOSTS_BY_SITE["github"])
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
    if budget.count >= IMAGE_MAX_COUNT:
        budget.exhausted = True
        ctx.warnings.append(
            f"Исчерпан лимит изображений ({IMAGE_MAX_COUNT}), "
            "дальнейшие изображения пропущены"
        )
        return image
    remaining = IMAGE_MAX_TOTAL_BYTES - budget.total_bytes
    if remaining <= 0:
        budget.exhausted = True
        ctx.warnings.append(
            "Исчерпан общий лимит размера изображений "
            f"({IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
            "дальнейшие изображения пропущены"
        )
        return image
    limit = min(IMAGE_MAX_BYTES, remaining)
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
        if remaining < IMAGE_MAX_BYTES:
            budget.exhausted = True
            budget.cache[key] = None
            ctx.warnings.append(
                "Исчерпан общий лимит размера изображений "
                f"({IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
                "дальнейшие изображения пропущены"
            )
            return image
        budget.cache[key] = None
        ctx.warnings.append(
            f"Пропущено изображение {display}: превышен лимит "
            f"{IMAGE_MAX_BYTES // (1024 * 1024)} MiB"
        )
        return image
    except _ImageSkip as exc:
        budget.cache[key] = None
        ctx.warnings.append(f"Пропущено изображение {display}: {exc}")
        return image
    if budget.total_bytes + len(data) > IMAGE_MAX_TOTAL_BYTES:
        budget.exhausted = True
        budget.cache[key] = None
        ctx.warnings.append(
            "Исчерпан общий лимит размера изображений "
            f"({IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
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
                    allowed_hosts=HABR_PAGE_HOSTS,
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
                        allowed_hosts=HABR_PAGE_HOSTS,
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
            if depth >= CRAWL_MAX_DEPTH:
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
                if len(scheduled) >= CRAWL_MAX_DOCUMENTS:
                    raise CrawlLimitError(
                        "Превышен лимит документов обхода "
                        f"({CRAWL_MAX_DOCUMENTS})"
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
    timeout: float = DEFAULT_TIMEOUT,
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
    timeout: float = DEFAULT_TIMEOUT,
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
    timeout: float = DEFAULT_TIMEOUT,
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
