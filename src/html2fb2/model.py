"""Extracted article data model."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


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
    anchor: str | None = None
    level: int = 2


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


def _chapter_anchor(part: int) -> str:
    return f"part-{part}"
