"""Shared date and text helpers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from functools import lru_cache

from bs4 import BeautifulSoup, Comment, Tag

from html2fb2 import settings
from html2fb2.model import Article, Image, Inline, Text, _INLINE_WRAPPERS


@lru_cache(maxsize=8)
def _ru_date_re_for(months: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(
        r"(\d{1,2})\s+("
        + "|".join(re.escape(name) for name in months)
        + r")\s+(\d{4})",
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
    if settings.RU_MONTHS:
        match = _ru_date_re_for(tuple(settings.RU_MONTHS)).search(text)
        if match:
            month = settings.RU_MONTHS.get(match.group(2).lower())
            if month is not None:
                try:
                    return date(int(match.group(3)), month, int(match.group(1)))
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
    return f"{value.day} {settings.RU_MONTH_NAMES[value.month]} {value.year}"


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


def _collect_unique_authors(chapters: Sequence[Article]) -> list[str]:
    authors: list[str] = []
    for chapter in chapters:
        author = chapter.author.strip()
        if author and author not in authors:
            authors.append(author)
    if not authors:
        authors.append(settings.NEUTRAL_AUTHOR)
    return authors
