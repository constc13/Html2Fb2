from __future__ import annotations

from html2fb2.extract import extract_article
from html2fb2.model import (
    Image,
    ListBlock,
    Paragraph,
    Subtitle,
    TableBlock,
    _INLINE_WRAPPERS,
)

PAGE_URL = "https://example.com/article"


def _collect_inlines(inlines: list, images: list[Image]) -> None:
    for node in inlines:
        if isinstance(node, Image):
            images.append(node)
        elif isinstance(node, _INLINE_WRAPPERS):
            _collect_inlines(node.children, images)


def _collect_blocks(blocks: list, images: list[Image]) -> None:
    for block in blocks:
        if isinstance(block, Image):
            images.append(block)
        elif isinstance(block, (Paragraph, Subtitle)):
            _collect_inlines(block.inlines, images)
        elif isinstance(block, ListBlock):
            for item in block.items:
                _collect_inlines(item.inlines, images)
                _collect_blocks(item.children, images)
        elif isinstance(block, TableBlock):
            for row in block.rows:
                for cell in row.cells:
                    _collect_inlines(cell.inlines, images)


def extract_images(body: str) -> list[Image]:
    html = (
        "<!DOCTYPE html>"
        '<html lang="ru"><head><meta charset="utf-8">'
        "<title>Статья</title></head><body><article><h1>Статья</h1>"
        f"<p>Основной текст.</p>{body}</article></body></html>"
    )
    article = extract_article(html, PAGE_URL, include_images=True)
    images: list[Image] = []
    _collect_blocks(article.blocks, images)
    return images


def test_srcset_url_with_comma_is_not_split() -> None:
    images = extract_images(
        '<p><img src="/img/fallback.png" '
        'srcset="/img/a,b.png 2x, /img/small.png 1x" alt="Запятая"></p>'
    )
    assert [image.src for image in images] == ["https://example.com/img/a,b.png"]


def test_srcset_invalid_descriptors_are_ignored_and_fall_back_to_src() -> None:
    images = extract_images(
        '<p><img src="/img/fallback.png" '
        'srcset="/img/zero.png 0w, /img/zero-x.png 0x, '
        '/img/negative.png -1x, /img/words.png abc, '
        '/img/inf.png 1e999x, /img/extra.png 2x 3x" '
        'alt="Невалидные"></p>'
    )
    assert [image.src for image in images] == [
        "https://example.com/img/fallback.png"
    ]


def test_srcset_invalid_candidate_is_ignored_next_to_valid() -> None:
    images = extract_images(
        '<p><img src="/img/fallback.png" '
        'srcset="/img/extra.png 2x 3x, /img/good.png 1x" '
        'alt="Один валидный"></p>'
    )
    assert [image.src for image in images] == ["https://example.com/img/good.png"]


def test_srcset_does_not_mix_width_and_density_scores() -> None:
    images = extract_images(
        '<p><img src="/img/fallback.png" '
        'srcset="/img/density.png 10x, /img/w1.png 100w, /img/w2.png 200w" '
        'alt="Ширина"></p>'
        '<p><img src="/img/fallback.png" '
        'srcset="/img/huge-density.png 100x, /img/width.png 5w" '
        'alt="Ширина-2"></p>'
        '<p><img src="/img/fallback.png" '
        'srcset="/img/d1.png 1x, /img/d2.png 3x" alt="Плотность"></p>'
    )
    assert [image.src for image in images] == [
        "https://example.com/img/w2.png",
        "https://example.com/img/width.png",
        "https://example.com/img/d2.png",
    ]


def test_srcset_tie_chooses_first_declared_candidate() -> None:
    images = extract_images(
        '<p><img src="/img/fallback.png" '
        'srcset="/img/first.png 2x, /img/second.png 2x" alt="Плотность"></p>'
        '<p><img src="/img/fallback.png" '
        'srcset="/img/first-w.png 500w, /img/second-w.png 500w" alt="Ширина"></p>'
        '<p><img src="/img/fallback.png" '
        'srcset="/img/first-default.png, /img/second-default.png 1x" '
        'alt="По умолчанию"></p>'
        '<p><img src="/img/fallback.png" '
        'srcset="/img/plain.png, /img/retina.png 2x" alt="1x"></p>'
    )
    assert [image.src for image in images] == [
        "https://example.com/img/first.png",
        "https://example.com/img/first-w.png",
        "https://example.com/img/first-default.png",
        "https://example.com/img/retina.png",
    ]


def test_picture_combines_sources_and_img_srcset() -> None:
    images = extract_images(
        "<figure><picture>"
        '<source srcset="/img/s1.png 300w">'
        '<source srcset="/img/s2.png 800w">'
        '<img src="/img/fallback.png" '
        'srcset="/img/i1.png 100w, /img/i2.png 700w" alt="Схема">'
        "</picture></figure>"
        "<figure><picture>"
        '<source srcset="/img/source.png 200w">'
        '<img src="/img/fallback.png" '
        'srcset="/img/imgset.png 900w" alt="ImgSet">'
        "</picture></figure>"
    )
    assert [image.src for image in images] == [
        "https://example.com/img/s2.png",
        "https://example.com/img/imgset.png",
    ]
    assert [image.alt for image in images] == ["Схема", "ImgSet"]


def test_picture_tie_returns_first_source_in_document_order() -> None:
    images = extract_images(
        "<figure><picture>"
        '<source srcset="/img/s1.png 2x">'
        '<source srcset="/img/s2.png 2x">'
        '<img src="/img/fallback.png" alt="Ничья">'
        "</picture></figure>"
    )
    assert [image.src for image in images] == ["https://example.com/img/s1.png"]


def test_picture_falls_back_to_img_src_only_without_valid_candidates() -> None:
    images = extract_images(
        "<figure><picture>"
        '<source srcset="/img/bad.png 0w">'
        '<source srcset="data:image/png;base64,AAAA 2x">'
        '<img src="/img/fallback.png" '
        'srcset="data:image/png;base64,BBBB 3x" alt="Fallback">'
        "</picture></figure>"
        "<figure><picture>"
        '<source srcset="/img/valid.png 50w">'
        '<img src="/img/fallback.png" alt="Valid">'
        "</picture></figure>"
    )
    assert [image.src for image in images] == [
        "https://example.com/img/fallback.png",
        "https://example.com/img/valid.png",
    ]


def test_img_srcset_skips_data_urls_with_commas() -> None:
    images = extract_images(
        '<p><img src="/img/fallback.png" '
        'srcset="data:image/png;base64,AAAA 100x, /img/real.png 1x" '
        'alt="Смешанный data"></p>'
        '<p><img src="/img/fallback.png" '
        'srcset="data:image/png;base64,AAAA 2x" alt="Только data"></p>'
    )
    assert [image.src for image in images] == [
        "https://example.com/img/real.png",
        "https://example.com/img/fallback.png",
    ]
