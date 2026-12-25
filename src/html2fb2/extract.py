"""HTML extraction into the article block model."""

from __future__ import annotations

import re
from datetime import date

from bs4 import BeautifulSoup, Tag

from html2fb2 import settings
from html2fb2.errors import ExtractionError
from html2fb2.habr import (
    _ChapterIndex,
    _article_key,
    _book_title_from_chapter_title,
    _check_chapter_matches,
    _clean_chapter_blocks,
    _extract_habr_article,
    _missing_parts,
    _parse_habr_article_url,
    _parse_habr_bare_article_id,
    _parse_part_title,
    _raise_part_gap,
    _same_heading_text,
    _strip_navigation_list,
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
    _iter_inline_links,
    _normalize_inlines,
    _page_title,
    _walk_blocks,
)
from html2fb2.model import (
    Article,
    Block,
    CodeBlock,
    SectionHeading,
    Subtitle,
)
from html2fb2.text import (
    _clean_published_text,
    _element_text,
    _normalize_author,
    _normalize_space,
    _parse_date_text,
    _russian_date_text,
)

__all__ = [
    "_ChapterIndex",
    "_article_key",
    "_book_title_from_chapter_title",
    "_check_chapter_matches",
    "_clean_chapter_blocks",
    "_iter_inline_links",
    "_missing_parts",
    "_normalize_space",
    "_parse_habr_article_url",
    "_parse_habr_bare_article_id",
    "_parse_part_title",
    "_raise_part_gap",
    "_same_heading_text",
    "_strip_navigation_list",
]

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
