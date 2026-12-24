from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from lxml import etree

from html2fb2.convert import (
    Article,
    Book,
    ExtractionError,
    FetchError,
    Paragraph,
    Text,
    extract_article,
    html_to_fb2,
    render_book_fb2,
    render_fb2,
    save_fb2,
)
from html2fb2.settings import FB2_NS, XLINK_NS

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
XSD_PATH = ROOT / ".opencode" / "skills" / "fb-skill" / "references" / "fb21.xsd"
XLINK_XSD_PATH = XSD_PATH.with_name("xlink.xsd")
NS = {"fb": FB2_NS, "xlink": XLINK_NS}

PART1_URL = "https://habr.com/ru/company/macloud/blog/700001/"
PART2_URL = "https://habr.com/ru/company/macloud/blog/700002/"
PART3_URL = "https://habr.com/ru/company/macloud/blog/700003/"
CANONICAL1_URL = "https://habr.com/ru/companies/macloud/articles/700001/"
CANONICAL2_URL = "https://habr.com/ru/companies/macloud/articles/700002/"
CANONICAL3_URL = "https://habr.com/ru/companies/macloud/articles/700003/"
SINGLE_URL = "https://habr.com/ru/companies/macloud/articles/700099/"

PART_FILES = {
    "700001": "habr_part1.html",
    "700002": "habr_part2.html",
    "700003": "habr_part3.html",
}
PART_TITLES = [
    "Карманная книга по TypeScript. Часть 1. Основы",
    "Карманная книга по TypeScript. Часть 2. Типы на каждый день",
    "Карманная книга по TypeScript. Часть 3. Сужение типов",
]


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def insert_after_nav_list(html: str, snippet: str) -> str:
    """Insert *snippet* right after the parts table of contents."""
    tokens = list(
        re.finditer(
            r"<(?P<close>/?)ul\b(?:[^<>\"']|\"[^\"]*\"|'[^']*')*>",
            html,
            flags=re.IGNORECASE,
        )
    )
    open_tokens: list[re.Match[str]] = []
    for token in tokens:
        if not token.group(1):
            open_tokens.append(token)
            continue
        if not open_tokens:
            continue
        start = open_tokens.pop()
        block = html[start.start() : token.end()]
        if all(
            f"/blog/{article_id}/" in block
            or f"/articles/{article_id}/" in block
            for article_id in PART_FILES
        ):
            return f"{html[: token.end()]}\n{snippet}{html[token.end() :]}"
    raise AssertionError("parts navigation list not found in fixture")


def test_insert_after_nav_list_handles_class_and_nested_lists() -> None:
    html = load_fixture("habr_part1.html")
    snippet = "<p>Вставленный после оглавления фрагмент</p>"

    classed = html.replace('          <ul>\n', '          <ul class="parts">\n', 1)
    classed_expected = classed.replace(
        "          </ul><br/>\n",
        f"          </ul>\n{snippet}<br/>\n",
        1,
    )
    assert insert_after_nav_list(classed, snippet) == classed_expected

    nested = html.replace(
        "          </ul><br/>\n",
        "            <li>Вложенный список<ul>"
        '<li><a href="https://example.org/nested">Вложенная ссылка</a></li>'
        "</ul></li>\n          </ul><br/>\n",
        1,
    )
    nested_expected = nested.replace(
        "          </ul><br/>\n",
        f"          </ul>\n{snippet}<br/>\n",
        1,
    )
    assert insert_after_nav_list(nested, snippet) == nested_expected


def test_insert_after_nav_list_handles_quoted_gt_and_unclosed_earlier_list() -> None:
    html = load_fixture("habr_part1.html")
    snippet = "<p>Вставленный после оглавления фрагмент</p>"

    quoted = html.replace(
        "          <ul>\n",
        '          <ul data-note="1 > 0" data-template="</ul>">\n',
        1,
    )
    quoted_expected = quoted.replace(
        "          </ul><br/>\n",
        f"          </ul>\n{snippet}<br/>\n",
        1,
    )
    assert insert_after_nav_list(quoted, snippet) == quoted_expected

    unclosed = html.replace(
        '      <div class="article-formatted-body article-formatted-body_version-1">',
        '      <div class="article-formatted-body article-formatted-body_version-1">\n'
        "          <ul><li>Незакрытый список",
        1,
    )
    unclosed_expected = unclosed.replace(
        "          </ul><br/>\n",
        f"          </ul>\n{snippet}<br/>\n",
        1,
    )
    assert insert_after_nav_list(unclosed, snippet) == unclosed_expected


def parse_fb2(xml: str) -> etree._Element:
    return etree.fromstring(xml.encode("utf-8"))


def internal_links(element: etree._Element) -> list[etree._Element]:
    return [
        link
        for link in element.xpath(".//fb:a", namespaces=NS)
        if (link.get(f"{{{XLINK_NS}}}href") or "").startswith("#")
    ]


def internal_hrefs(element: etree._Element) -> list[str]:
    return [link.get(f"{{{XLINK_NS}}}href") or "" for link in internal_links(element)]


def normalize_text(text: str) -> str:
    return " ".join(text.split())


def validate_against_xsd(xml: str) -> None:
    if not XSD_PATH.exists():
        pytest.skip("FB2 XSD schema is not available")
    fb2_doc = etree.parse(str(XSD_PATH))
    if XLINK_XSD_PATH.exists():
        xs_ns = "http://www.w3.org/2001/XMLSchema"
        xlink_import = etree.Element(f"{{{xs_ns}}}import")
        xlink_import.set("namespace", XLINK_NS)
        xlink_import.set("schemaLocation", XLINK_XSD_PATH.resolve().as_uri())
        fb2_doc.getroot().insert(0, xlink_import)
    schema = etree.XMLSchema(fb2_doc)
    root = parse_fb2(xml)
    assert schema.validate(root), "\n".join(str(error) for error in schema.error_log)


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def make_habr_handler(
    records: list[str],
    *,
    overrides: dict[str, str] | None = None,
    fail_id: str | None = None,
):
    overrides = overrides or {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        path = urlsplit(url).path
        old_match = re.match(r"^/ru/company/macloud/blog/(\d+)/$", path)
        if old_match:
            article_id = old_match.group(1)
            return httpx.Response(
                301,
                headers={
                    "location": (
                        "https://habr.com/ru/companies/macloud/articles/"
                        f"{article_id}/"
                    )
                },
                request=request,
            )
        new_match = re.match(r"^/ru/companies/macloud/articles/(\d+)/$", path)
        if not new_match:
            return httpx.Response(404, text="not found", request=request)
        article_id = new_match.group(1)
        if article_id == fail_id:
            return httpx.Response(500, text="server error", request=request)
        if article_id in overrides:
            text = overrides[article_id]
        elif article_id in PART_FILES:
            text = load_fixture(PART_FILES[article_id])
        else:
            return httpx.Response(404, text="not found", request=request)
        return httpx.Response(
            200,
            text=text,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    return handler


def top_sections(root: etree._Element) -> list[etree._Element]:
    return root.xpath("./fb:body/fb:section", namespaces=NS)


def section_title(section: etree._Element) -> str:
    return normalize_text(
        "".join(section.xpath("./fb:title//text()", namespaces=NS))
    )


def test_habr_metadata_is_clean_and_date_is_recognized() -> None:
    article1 = extract_article(load_fixture("habr_part1.html"), PART1_URL)
    assert article1.title == PART_TITLES[0]
    assert article1.author == "owlofmacloud"
    assert article1.published == date(2021, 5, 29)
    assert article1.published_text == "29 мая 2021"
    assert article1.source_url == CANONICAL1_URL
    assert article1.lang == "ru"

    article3 = extract_article(load_fixture("habr_part3.html"), PART3_URL)
    assert article3.title == PART_TITLES[2]
    assert article3.author == "S_ILya"
    assert article3.published == date(2021, 6, 2)
    assert article3.published_text == "2 июня 2021"
    assert article3.source_url == CANONICAL3_URL

    xml = render_fb2(article3)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    author = root.find("./fb:description/fb:title-info/fb:author", namespaces=NS)
    assert author is not None
    assert author.findtext("fb:nickname", namespaces=NS) == "S_ILya"
    assert author.find("fb:first-name", namespaces=NS) is None
    title_date = root.find("./fb:description/fb:title-info/fb:date", namespaces=NS)
    assert title_date is not None
    assert title_date.get("value") == "2021-06-02"
    assert title_date.text == "2 июня 2021"
    body_text = normalize_text(
        "".join(root.xpath("./fb:body//text()", namespaces=NS))
    )
    for forbidden in (
        "Время чтения",
        "Хабы:",
        "Теги:",
        "Комментарии",
        "2 июня 2021",
    ):
        assert forbidden not in body_text
    for expected in ("Уникальный текст третьей части.", "Текст про тип never."):
        assert expected in body_text


def test_habr_single_local_html_without_chapters_converts_as_before() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500, text="unexpected fetch", request=request)

    with make_client(handler) as client:
        xml = html_to_fb2(FIXTURES / "habr_single.html", client=client)

    assert calls == []
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.findtext(
        "./fb:description/fb:title-info/fb:book-title", namespaces=NS
    ) == "Одиночная статья про TypeScript"
    author = root.find("./fb:description/fb:title-info/fb:author", namespaces=NS)
    assert author is not None
    assert author.findtext("fb:nickname", namespaces=NS) == "S_ILya"
    title_date = root.find("./fb:description/fb:title-info/fb:date", namespaces=NS)
    assert title_date is not None and title_date.get("value") == "2021-06-05"
    assert root.findtext("./fb:description/fb:document-info/fb:src-url", namespaces=NS) == (
        SINGLE_URL
    )
    body_text = normalize_text(
        "".join(root.xpath("./fb:body//text()", namespaces=NS))
    )
    for expected in (
        "Текст одиночной статьи с ссылкой.",
        "Первый раздел",
        "Содержимое первого раздела.",
        "const answer = 42",
    ):
        assert expected in body_text
    for forbidden in ("Время чтения", "Хабы:", "Теги:"):
        assert forbidden not in body_text


def test_habr_book_conversion_order_metadata_nested_sections_and_xsd(
    tmp_path: Path,
) -> None:
    records: list[str] = []
    output = tmp_path / "Out" / "book.fb2"
    with make_client(make_habr_handler(records)) as client:
        saved = save_fb2(PART1_URL, output=output, client=client)

    assert saved == output
    xml = output.read_text(encoding="utf-8")
    validate_against_xsd(xml)
    root = parse_fb2(xml)

    title_info = root.find("./fb:description/fb:title-info", namespaces=NS)
    assert title_info is not None
    assert title_info.findtext("fb:book-title", namespaces=NS) == (
        "Карманная книга по TypeScript"
    )
    assert title_info.find("fb:date", namespaces=NS) is None
    # Сборник не получает аннотацию из метаданных отдельной части.
    assert title_info.find("fb:annotation", namespaces=NS) is None
    authors = title_info.findall("fb:author", namespaces=NS)
    assert [author.findtext("fb:nickname", namespaces=NS) for author in authors] == [
        "owlofmacloud",
        "S_ILya",
    ]
    for author in authors:
        assert author.find("fb:first-name", namespaces=NS) is None
        assert author.find("fb:last-name", namespaces=NS) is None
    assert root.findtext("./fb:description/fb:document-info/fb:src-url", namespaces=NS) == (
        CANONICAL1_URL
    )
    assert normalize_text(
        "".join(root.xpath("./fb:body/fb:title//text()", namespaces=NS))
    ) == "Карманная книга по TypeScript"

    sections = top_sections(root)
    assert len(sections) == 3
    assert [section.get("id") for section in sections] == [
        "part-1",
        "part-2",
        "part-3",
    ]
    assert [section_title(section) for section in sections] == PART_TITLES

    chapter1, chapter2, chapter3 = sections
    expected_dates = ("29 мая 2021", "30 мая 2021", "2 июня 2021")
    for chapter, expected_date in zip(sections, expected_dates):
        date_paragraphs = chapter.xpath("./fb:section[1]/fb:p[1]", namespaces=NS)
        assert len(date_paragraphs) == 1
        assert normalize_text("".join(date_paragraphs[0].itertext())) == expected_date
    nested1 = chapter1.xpath("./fb:section", namespaces=NS)
    assert [
        normalize_text("".join(part.xpath("./fb:title//text()", namespaces=NS)))
        for part in nested1
    ] == ["", "Проверка статических типов", "Ошибки, не являющиеся исключениями"]
    chapter1_text = normalize_text("".join(chapter1.itertext()))
    for expected in (
        "Введение первой части:",
        "жирный",
        "курсив",
        "Текст раздела про статические типы.",
        "Подзаголовок с кодом",
        "Первый пункт",
        "Второй пункт",
        "Операция",
        "Сложение",
        "Сумма",
        "Текст второго раздела первой части.",
    ):
        assert expected in chapter1_text
    chapter1_code = chapter1.xpath(
        ".//fb:poem//fb:code/text() | .//fb:p/fb:code/text()", namespaces=NS
    )
    assert "const message = 'Hello World'" in chapter1_code
    assert "message.toLowerCase()" in chapter1_code
    assert all("\n" not in line for line in chapter1_code)
    message_poem = next(
        poem
        for poem in chapter1.xpath(".//fb:poem", namespaces=NS)
        if any(
            (code.text or "") == "const message = 'Hello World'"
            for code in poem.xpath(".//fb:stanza/fb:v/fb:code", namespaces=NS)
        )
    )
    assert [
        [code.text for code in stanza.xpath("./fb:v/fb:code", namespaces=NS)]
        for stanza in message_poem.findall("fb:stanza", namespaces=NS)
    ] == [
        ["const message = 'Hello World'"],
        ["message.toLowerCase()"],
    ]
    assert chapter1.xpath(".//fb:empty-line", namespaces=NS) == []
    assert "├────────┼─────────┤" in chapter1_code
    assert any("Операция" in line and "Результат" in line for line in chapter1_code)
    assert any("│Сложение│Сумма····│" in line for line in chapter1_code)
    chapter1_subtitles = chapter1.xpath(".//fb:subtitle//text()", namespaces=NS)
    assert "Подзаголовок с кодом" in chapter1_subtitles
    assert "жирный" in chapter1.xpath(".//fb:strong//text()", namespaces=NS)
    assert "курсив" in chapter1.xpath(".//fb:emphasis//text()", namespaces=NS)

    nested2 = chapter2.xpath("./fb:section", namespaces=NS)
    assert [
        normalize_text("".join(part.xpath("./fb:title//text()", namespaces=NS)))
        for part in nested2
    ] == ["", "Примитивы", "Массивы"]
    chapter2_text = normalize_text("".join(chapter2.itertext()))
    assert "Уникальный текст второй части." in chapter2_text
    assert "Текст про примитивы string и number." in chapter2_text
    assert "function identity(arg: number): number {" in chapter2_text

    nested3 = chapter3.xpath("./fb:section", namespaces=NS)
    assert [
        normalize_text("".join(part.xpath("./fb:title//text()", namespaces=NS)))
        for part in nested3
    ] == ["", "Защитник типа typeof", "Тип never"]
    chapter3_text = normalize_text("".join(chapter3.itertext()))
    assert "Уникальный текст третьей части." in chapter3_text
    assert "Текст про тип never." in chapter3_text
    assert "function padLeft(padding: number | string, input: string) {" in chapter3_text

    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    assert "Другие части" not in body_text
    for forbidden in (
        "Время чтения",
        "Хабы:",
        "Теги:",
        "Комментарии",
        "sourcecraft.dev",
    ):
        assert forbidden not in body_text

    all_links = body.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert all("70000" not in href for href in all_links)
    assert internal_hrefs(chapter1) == ["#part-1", "#part-2", "#part-3"]
    assert all("70000" not in href for href in chapter2.xpath(".//fb:a/@xlink:href", namespaces=NS))
    assert all("70000" not in href for href in chapter3.xpath(".//fb:a/@xlink:href", namespaces=NS))
    for expected_href in (
        "https://typescript-handbook.ru/",
        "https://example.org/ts-docs",
        "https://www.typescriptlang.org/docs/handbook/intro.html",
        "https://developer.mozilla.org/ru/docs/Web/JavaScript",
        "https://example.org/narrowing",
    ):
        assert expected_href in all_links

    assert records == [
        PART1_URL,
        CANONICAL1_URL,
        PART2_URL,
        CANONICAL2_URL,
        PART3_URL,
        CANONICAL3_URL,
    ]
    assert list(output.parent.glob("*.tmp")) == []


def test_habr_book_navigation_links_point_to_chapter_sections() -> None:
    records: list[str] = []
    with make_client(make_habr_handler(records)) as client:
        xml = html_to_fb2(PART1_URL, client=client)

    validate_against_xsd(xml)
    root = parse_fb2(xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    sections = top_sections(root)
    assert [section.get("id") for section in sections] == [
        "part-1",
        "part-2",
        "part-3",
    ]

    nav_links = internal_links(sections[0])
    assert [link.get(f"{{{XLINK_NS}}}href") for link in nav_links] == [
        "#part-1",
        "#part-2",
        "#part-3",
    ]
    assert [normalize_text("".join(link.itertext())) for link in nav_links] == [
        "Часть 1. Основы",
        "Часть 2. Типы на каждый день",
        "Часть 3. Сужение типов",
    ]
    section_ids = {section.get("id") for section in sections}
    for link in nav_links:
        href = link.get(f"{{{XLINK_NS}}}href")
        assert href is not None and href.startswith("#")
        assert href[1:] in section_ids

    all_links = body.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert all("70000" not in href for href in all_links)


def test_habr_book_can_start_from_url_file_and_needs_network_for_chapters(
    tmp_path: Path,
) -> None:
    url_file = tmp_path / "In" / "Карманная книга по TypeScript.url"
    url_file.parent.mkdir()
    url_file.write_text(
        f"[InternetShortcut]\nURL={PART1_URL}\n", encoding="utf-8"
    )

    records: list[str] = []
    output = tmp_path / "Out" / "book.fb2"
    with make_client(make_habr_handler(records)) as client:
        saved = save_fb2(url_file, output=output, client=client)

    assert saved == output
    root = parse_fb2(output.read_text(encoding="utf-8"))
    assert [section_title(section) for section in top_sections(root)] == PART_TITLES
    assert PART2_URL in records and PART3_URL in records

    local_records: list[str] = []
    with make_client(make_habr_handler(local_records)) as client:
        xml = html_to_fb2(FIXTURES / "habr_part1.html", client=client)
    local_root = parse_fb2(xml)
    validate_against_xsd(xml)
    assert [
        section_title(section) for section in top_sections(local_root)
    ] == PART_TITLES
    assert local_root.findtext(
        "./fb:description/fb:document-info/fb:src-url", namespaces=NS
    ) == CANONICAL1_URL
    assert not any("700001" in url for url in local_records)
    assert sorted(local_records) == sorted(
        [
            PART2_URL,
            CANONICAL2_URL,
            PART3_URL,
            CANONICAL3_URL,
        ]
    )


def test_habr_book_dedupes_parts_and_ignores_foreign_links() -> None:
    part1_html = load_fixture("habr_part1.html")
    injected = (
        '<li><a href="https://habr.com/ru/companies/macloud/articles/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n"
        '<li><a href="https://habr.com/ru/companies/other/articles/999999/">'
        "Часть 9. Чужая</a></li>\n"
        '<li><a href="https://example.org/part-9">Часть 9. Внешняя</a></li>\n'
        '<li><a href="https://habr.com/ru/companies/macloud/articles/888888/">'
        "Другое</a></li>\n"
    )
    part1_html = part1_html.replace("</ul><br/>", injected + "</ul><br/>", 1)
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)

    validate_against_xsd(xml)
    root = parse_fb2(xml)
    sections = top_sections(root)
    assert [section_title(section) for section in sections] == PART_TITLES
    assert not any("999999" in url or "888888" in url for url in records)
    assert not any("example.org" in url for url in records)
    assert records.count(PART2_URL) == 1
    assert records.count(CANONICAL2_URL) == 1
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Часть 9. Чужая" in body_text
    assert "Часть 9. Внешняя" in body_text
    assert "Другое" in body_text

    # Смешанный список всё равно распознаётся: ссылки на включённые главы
    # локализованы, посторонние пункты сохранены внешними ссылками.
    assert internal_hrefs(sections[0]) == [
        "#part-1",
        "#part-2",
        "#part-3",
        "#part-2",
    ]
    all_hrefs = root.xpath("//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert "https://habr.com/ru/companies/other/articles/999999/" in all_hrefs
    assert "https://example.org/part-9" in all_hrefs
    assert "https://habr.com/ru/companies/macloud/articles/888888/" in all_hrefs
    assert all("70000" not in href for href in all_hrefs)


def test_habr_book_adds_source_when_missing_from_navigation_list() -> None:
    part2_html = load_fixture("habr_part2.html")
    part2_html = part2_html.replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "",
        1,
    )
    assert 'blog/700002/">Часть 2.' not in part2_html
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700002": part2_html})
    ) as client:
        xml = html_to_fb2(PART2_URL, client=client)

    validate_against_xsd(xml)
    root = parse_fb2(xml)
    sections = top_sections(root)
    assert [section_title(section) for section in sections] == PART_TITLES
    assert root.findtext(
        "./fb:description/fb:document-info/fb:src-url", namespaces=NS
    ) == CANONICAL1_URL


def test_habr_book_rejects_gap_in_parts() -> None:
    part1_html = load_fixture("habr_part1.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        with pytest.raises(ExtractionError) as exc_info:
            html_to_fb2(PART1_URL, client=client)
    assert str(exc_info.value) == (
        "Список частей неполный или с пропусками: отсутствует часть 2"
    )
    assert PART3_URL not in records
    assert CANONICAL3_URL not in records


@pytest.mark.parametrize("excessive", ["1001", "1000000000"])
def test_habr_book_rejects_excessive_part_number(excessive: str) -> None:
    part1_html = load_fixture("habr_part1.html").replace(
        "Часть 3. Сужение типов</a>",
        f"Часть {excessive}. Сужение типов</a>",
        1,
    )
    with pytest.raises(ExtractionError, match="Слишком большой номер части"):
        extract_article(part1_html, PART1_URL)

    part1_title_html = load_fixture("habr_part1.html").replace(
        "<span>Карманная книга по TypeScript. Часть 1. Основы</span>",
        f"<span>Карманная книга по TypeScript. Часть {excessive}. Основы</span>",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_title_html})
    ) as client:
        with pytest.raises(ExtractionError, match="Слишком большой номер части"):
            html_to_fb2(PART1_URL, client=client)
    assert not any("700002" in url or "700003" in url for url in records)


def test_habr_ignores_foreign_link_with_excessive_part_number() -> None:
    part1_html = load_fixture("habr_part1.html").replace(
        "</ul><br/>",
        '<li><a href="https://example.com/part-1001">'
        "Часть 1001. Что-то</a></li>\n"
        "</ul><br/>",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)

    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert [section_title(section) for section in top_sections(root)] == PART_TITLES
    body_text = normalize_text(
        "".join(root.xpath("./fb:body//text()", namespaces=NS))
    )
    assert "Часть 1001. Что-то" in body_text


def test_habr_ignores_foreign_blog_part_link_with_excessive_part_number() -> None:
    part1_html = load_fixture("habr_part1.html").replace(
        "</ul><br/>",
        '<li><a href="https://habr.com/ru/companies/other/articles/999999/">'
        "Часть 1001. Чужая</a></li>\n</ul><br/>",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)

    validate_against_xsd(xml)
    root = parse_fb2(xml)
    sections = top_sections(root)
    assert [section_title(section) for section in sections] == PART_TITLES
    assert not any("999999" in url for url in records)
    body_text = normalize_text(
        "".join(root.xpath("./fb:body//text()", namespaces=NS))
    )
    assert "Часть 1001. Чужая" in body_text
    all_hrefs = root.xpath("//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert "https://habr.com/ru/companies/other/articles/999999/" in all_hrefs
    assert internal_hrefs(sections[0]) == ["#part-1", "#part-2", "#part-3"]


def test_habr_ignores_stray_part_link_with_excessive_part_number() -> None:
    html = load_fixture("habr_single.html").replace(
        '<p>Текст одиночной статьи с <a href="https://example.org/single">ссылкой</a>.</p>',
        "<p>Текст одиночной статьи, см. также "
        '<a href="https://habr.com/ru/companies/macloud/articles/700050/">'
        "Часть 1001. Случайная</a>.</p>",
        1,
    )
    article = extract_article(html, SINGLE_URL)
    assert article.chapters == []
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    hrefs = root.xpath("//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert "https://habr.com/ru/companies/macloud/articles/700050/" in hrefs
    assert not any(href.startswith("#part-") for href in hrefs)

    huge_html = html.replace(
        "Часть 1001. Случайная",
        f"Часть {'9' * 5000}. Случайная",
        1,
    )
    assert extract_article(huge_html, SINGLE_URL).chapters == []


def test_habr_book_keeps_foreign_habr_link_outside_chapters_external() -> None:
    part2_html = load_fixture("habr_part2.html").replace(
        "<p>Уникальный текст второй части.</p><br/>",
        "<p>Уникальный текст второй части. Ссылка: "
        '<a href="https://habr.com/ru/companies/other/articles/999998/">'
        "Часть 1001. Вне книги</a>.</p><br/>",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700002": part2_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)

    validate_against_xsd(xml)
    root = parse_fb2(xml)
    sections = top_sections(root)
    assert [section_title(section) for section in sections] == PART_TITLES
    assert not any("999998" in url for url in records)
    chapter2_text = normalize_text("".join(sections[1].itertext()))
    assert "Часть 1001. Вне книги" in chapter2_text
    chapter2_hrefs = sections[1].xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://habr.com/ru/companies/other/articles/999998/" in chapter2_hrefs
    assert not any(href.startswith("#part-") for href in chapter2_hrefs)


def test_habr_book_rejects_conflicting_part_links() -> None:
    part1_html = load_fixture("habr_part1.html").replace(
        "https://habr.com/ru/company/macloud/blog/700003/",
        "https://habr.com/ru/company/macloud/blog/700002/",
        1,
    )
    with pytest.raises(ExtractionError, match="Конфликт"):
        extract_article(part1_html, PART1_URL)

    other_part_html = load_fixture("habr_part1.html").replace(
        "https://habr.com/ru/company/macloud/blog/700003/",
        "https://habr.com/ru/company/macloud/blog/700002/",
        1,
    ).replace(
        "Часть 3. Сужение типов</a>",
        "Часть 4. Сужение типов</a>",
        1,
    )
    with pytest.raises(ExtractionError, match="Конфликт"):
        extract_article(other_part_html, PART1_URL)


def test_habr_local_html_without_canonical_infers_blog_and_keeps_local_src_url(
    tmp_path: Path,
) -> None:
    html = load_fixture("habr_part1.html").replace(
        '  <link rel="canonical" href="https://habr.com/ru/companies/macloud/articles/700001/">\n',
        "",
        1,
    ).replace(
        '  <meta property="og:url" content="https://habr.com/ru/companies/macloud/articles/700001/">\n',
        "",
        1,
    )
    assert "rel=\"canonical\"" not in html
    assert "og:url" not in html
    local_html = tmp_path / "part1.html"
    local_html.write_text(html, encoding="utf-8")
    records: list[str] = []
    with make_client(make_habr_handler(records)) as client:
        xml = html_to_fb2(local_html, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert [section_title(section) for section in top_sections(root)] == PART_TITLES
    # Навигационные ссылки используются только для сопоставления глав:
    # src-url локальной страницы остаётся локальным источником.
    assert root.findtext(
        "./fb:description/fb:document-info/fb:src-url", namespaces=NS
    ) == local_html.resolve().as_uri()
    hrefs = internal_hrefs(root)
    assert "#part-2" in hrefs and "#part-3" in hrefs


@pytest.mark.parametrize(
    ("new_title", "pattern"),
    [
        (
            "Часть 3. Типы на каждый день",
            "вместо ожидаемой части 2",
        ),
        (
            "Часть 2. Другое название",
            "не совпадает",
        ),
    ],
)
def test_habr_book_rejects_chapter_number_or_title_mismatch(
    new_title: str, pattern: str
) -> None:
    part2_html = load_fixture("habr_part2.html").replace(
        f"<span>{PART_TITLES[1]}</span>",
        f"<span>Карманная книга по TypeScript. {new_title}</span>",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700002": part2_html})
    ) as client:
        with pytest.raises(ExtractionError, match=pattern):
            html_to_fb2(PART1_URL, client=client)


def test_habr_book_chapter_fetch_error_is_atomic(tmp_path: Path) -> None:
    records: list[str] = []
    with make_client(make_habr_handler(records, fail_id="700002")) as client:
        with pytest.raises(FetchError, match="HTTP 500"):
            save_fb2(PART1_URL, output=tmp_path / "Out" / "new.fb2", client=client)
    assert not (tmp_path / "Out" / "new.fb2").exists()
    assert not (tmp_path / "Out").exists()

    output = tmp_path / "existing.fb2"
    output.write_text("old content", encoding="utf-8")
    with make_client(make_habr_handler(records, fail_id="700002")) as client:
        with pytest.raises(FetchError, match="HTTP 500"):
            save_fb2(PART1_URL, output=output, client=client)
    assert output.read_text(encoding="utf-8") == "old content"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["existing.fb2"]


def test_habr_nav_item_two_links_only_chapter_link_localized() -> None:
    # Пункт навигации с двумя ссылками похожим текстом: внутреннюю замену
    # получает только ссылка на реально включённую главу, вторая остаётся
    # внешней и не превращается в висячий якорь.
    part1_html = load_fixture("habr_part1.html").replace(
        '<li><a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a></li>",
        '<li><a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a> "
        '(<a href="https://example.org/part-3">Часть 3. Зеркало</a>)</li>',
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter1 = top_sections(root)[0]

    assert internal_hrefs(chapter1) == ["#part-1", "#part-2", "#part-3"]
    assert "https://example.org/part-3" in chapter1.xpath(
        ".//fb:a/@xlink:href", namespaces=NS
    )
    body_text = normalize_text(
        "".join(root.xpath("./fb:body//text()", namespaces=NS))
    )
    assert "Часть 3. Зеркало" in body_text
    assert not any("example.org" in url for url in records)


def test_habr_stray_part_link_keeps_single_article_mode(tmp_path: Path) -> None:
    # Случайная ссылка "Часть N" на тот же блог не переводит статью в режим
    # книги и не ломает обычную конвертацию.
    html = load_fixture("habr_single.html").replace(
        '<p>Текст одиночной статьи с <a href="https://example.org/single">ссылкой</a>.</p>',
        "<p>Текст одиночной статьи, см. также "
        '<a href="https://habr.com/ru/companies/macloud/articles/700050/">'
        "Часть 2. Случайная</a>.</p>",
        1,
    )
    article = extract_article(html, SINGLE_URL)
    assert article.chapters == []

    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(str(request.url))
        return httpx.Response(500, text="unexpected fetch", request=request)

    local_html = tmp_path / "single.html"
    local_html.write_text(html, encoding="utf-8")
    with make_client(handler) as client:
        xml = html_to_fb2(local_html, client=client)
    assert records == []
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.findtext(
        "./fb:description/fb:title-info/fb:book-title", namespaces=NS
    ) == "Одиночная статья про TypeScript"
    hrefs = root.xpath("//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert "https://habr.com/ru/companies/macloud/articles/700050/" in hrefs
    assert not any(href.startswith("#part-") for href in hrefs)


def test_habr_single_article_gets_annotation() -> None:
    # Одиночная Habr-статья снова получает аннотацию из og:description.
    article = extract_article(load_fixture("habr_single.html"), SINGLE_URL)
    assert article.annotation == "Краткое описание одиночной статьи."
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.findtext(
        "./fb:description/fb:title-info/fb:annotation/fb:p", namespaces=NS
    ) == "Краткое описание одиночной статьи."


def test_habr_caption_with_single_chapter_link_is_still_removed() -> None:
    # Список под подписью "Другие части:" распознаётся даже с одной ссылкой
    # на главу и удаляется из последующих частей вместе с подписью.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700001/">Часть 1. Основы</a></li>\n'
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "",
        1,
    )
    assert "blog/700001/" not in part3_html
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3 = top_sections(root)[2]
    chapter3_text = normalize_text("".join(chapter3.itertext()))
    assert "Другие части" not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_internal_body_h1_becomes_nested_section() -> None:
    # Заголовок h1 внутри article-formatted-body не подменяет заголовок
    # статьи, а сохраняется как вложенная секция.
    html = load_fixture("habr_single.html").replace(
        "<h2>Первый раздел</h2>",
        "<h1>Внутренний заголовок тела</h1>",
        1,
    )
    article = extract_article(html, SINGLE_URL)
    assert article.title == "Одиночная статья про TypeScript"
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    section_titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in top_sections(root)
    ]
    assert "Внутренний заголовок тела" in section_titles


def test_habr_subtitle_caption_participates_in_series_detection() -> None:
    # Подпись "Другие части", оформленная как h3, учитывается при
    # определении серии так же, как обычный параграф.
    html = load_fixture("habr_single.html").replace(
        '<p>Текст одиночной статьи с <a href="https://example.org/single">ссылкой</a>.</p>',
        "<h3>Другие части:</h3>"
        "<ul><li>"
        '<a href="https://habr.com/ru/companies/macloud/articles/700050/">'
        "Часть 2. Случайная</a></li></ul>"
        '<p>Текст одиночной статьи с <a href="https://example.org/single">ссылкой</a>.</p>',
        1,
    )
    article = extract_article(html, SINGLE_URL)
    assert [(chapter.part, chapter.article_id) for chapter in article.chapters] == [
        (2, "700050")
    ]

    # Посторонний заголовок подписью не считается.
    stray = html.replace("<h3>Другие части:</h3>", "<h3>Другие статьи:</h3>", 1)
    assert extract_article(stray, SINGLE_URL).chapters == []


def test_habr_repeated_nav_list_keeps_foreign_and_mixed_items() -> None:
    part2_html = load_fixture("habr_part2.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Смешанный пункт: "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n"
        '            <li><a href="https://example.org/other">'
        "Посторонняя ссылка</a></li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700002": part2_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter2 = top_sections(root)[1]
    chapter2_text = normalize_text("".join(chapter2.itertext()))
    # Список и подпись сохранены, потому что в них осталось содержимое.
    assert "Другие части" in chapter2_text
    assert "Смешанный пункт:" in chapter2_text
    assert "Посторонняя ссылка" in chapter2_text
    assert "Часть 1. Основы" not in chapter2_text
    assert "Часть 3. Сужение типов" not in chapter2_text
    hrefs = chapter2.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://example.org/other" in hrefs
    assert not any("70000" in href for href in hrefs)
    assert not any(href.startswith("#part-") for href in hrefs)


def test_habr_conflicting_links_to_one_part_still_raise() -> None:
    # Конфликт обнаруживается до решения "это серия": даже единственный
    # номер части с двумя разными статьями даёт ошибку.
    html = load_fixture("habr_single.html").replace(
        '<p>Текст одиночной статьи с <a href="https://example.org/single">ссылкой</a>.</p>',
        '<p>См. <a href="https://habr.com/ru/companies/macloud/articles/700050/">'
        "Часть 2. Первая</a> и "
        '<a href="https://habr.com/ru/companies/macloud/articles/700051/">'
        "Часть 2. Вторая</a>.</p>",
        1,
    )
    with pytest.raises(ExtractionError, match="Конфликт списка частей"):
        extract_article(html, SINGLE_URL)


def test_habr_local_source_without_self_link_infers_internal_anchor(
    tmp_path: Path,
) -> None:
    html = (
        load_fixture("habr_part2.html")
        .replace(
            '  <link rel="canonical" href="https://habr.com/ru/companies/macloud/articles/700002/">\n',
            "",
            1,
        )
        .replace(
            '  <meta property="og:url" content="https://habr.com/ru/companies/macloud/articles/700002/">\n',
            "",
            1,
        )
        .replace(
            '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
            "",
            1,
        )
    )
    assert 'rel="canonical"' not in html
    assert "og:url" not in html
    assert 'blog/700002/">Часть 2.' not in html
    local_html = tmp_path / "part2.html"
    local_html.write_text(html, encoding="utf-8")
    records: list[str] = []
    with make_client(make_habr_handler(records)) as client:
        xml = html_to_fb2(local_html, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert [section_title(section) for section in top_sections(root)] == PART_TITLES
    # src-url остаётся локальным: найденный id используется только для якорей.
    assert root.findtext(
        "./fb:description/fb:document-info/fb:src-url", namespaces=NS
    ) == local_html.resolve().as_uri()
    assert not any("700002" in url for url in records)
    hrefs = internal_hrefs(root)
    # Оглавление части 1 ссылается на исходную часть 2: ссылка внутренняя,
    # хотя у локального источника нет собственного URL в навигации.
    assert "#part-2" in hrefs

    # Неоднозначные совпадения не угадываются: части 1 и 3 указывают для
    # части 2 разные статьи, поэтому внутренний якорь не создаётся.
    part1_alt = load_fixture("habr_part1.html").replace(
        "https://habr.com/ru/company/macloud/blog/700002/",
        "https://habr.com/ru/company/macloud/blog/700050/",
        1,
    )
    part3_alt = load_fixture("habr_part3.html").replace(
        "https://habr.com/ru/company/macloud/blog/700002/",
        "https://habr.com/ru/company/macloud/blog/700051/",
        1,
    )
    with make_client(
        make_habr_handler([], overrides={"700001": part1_alt, "700003": part3_alt})
    ) as client:
        ambiguous_xml = html_to_fb2(local_html, client=client)
    ambiguous_root = parse_fb2(ambiguous_xml)
    assert "#part-2" not in internal_hrefs(ambiguous_root)


def test_habr_repeated_nav_list_tidies_orphan_punctuation() -> None:
    # После удаления ссылки из смешанного пункта не остаётся «Хвост .» или
    # пустых скобок; содержащийся текст сохраняется.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Хвост "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>.</li>\n"
        "            <li>("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>)</li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "Хвост." in chapter3_text
    assert "Хвост ." not in chapter3_text
    assert "()" not in chapter3_text


def test_habr_repeated_nav_list_cleans_nested_lists() -> None:
    # Ссылки на главы удаляются и из вложенных списков; внешние ссылки и
    # текст сохраняются.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Родительский пункт"
        "<ul>"
        '<li><a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>"
        '<li><a href="https://example.org/nested">Вложенный внешний</a></li>'
        "</ul></li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3 = top_sections(root)[2]
    chapter3_text = normalize_text("".join(chapter3.itertext()))
    assert "Родительский пункт" in chapter3_text
    assert "Вложенный внешний" in chapter3_text
    chapter3_hrefs = chapter3.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://example.org/nested" in chapter3_hrefs
    assert not any("700002" in href for href in chapter3_hrefs)


def test_habr_caption_inside_list_item_does_not_start_series() -> None:
    # Подпись внутри пункта списка не становится верхнеуровневым блоком,
    # поэтому не включает режим книги.
    html = load_fixture("habr_single.html").replace(
        '<p>Текст одиночной статьи с <a href="https://example.org/single">ссылкой</a>.</p>',
        "<ul><li><p>Другие части:</p>"
        '<a href="https://habr.com/ru/companies/macloud/articles/700050/">'
        "Часть 2. Случайная</a></li></ul>",
        1,
    )
    assert extract_article(html, SINGLE_URL).chapters == []


def test_habr_part1_repeated_nav_list_keeps_foreign_items() -> None:
    # В части 1 оглавление остаётся один раз; из повторного списка
    # удаляются только ссылки на включённые главы, внешние пункты и
    # остальной текст статьи сохраняются.
    repeated = (
        "          <p>Другие части:</p><br/>\n"
        "          <ul>\n"
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n"
        "            <li>Смешанный пункт "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>.</li>\n"
        '            <li><a href="https://example.org/other-nav">'
        "Посторонняя ссылка</a></li>\n"
        "          </ul><br/>\n"
    )
    part1_html = insert_after_nav_list(load_fixture("habr_part1.html"), repeated)
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter1 = top_sections(root)[0]
    chapter1_text = normalize_text("".join(chapter1.itertext()))
    assert internal_hrefs(chapter1) == ["#part-1", "#part-2", "#part-3"]
    assert chapter1_text.count("Часть 2. Типы на каждый день") == 1
    assert chapter1_text.count("Часть 3. Сужение типов") == 1
    assert "Другие части" in chapter1_text
    assert "Смешанный пункт." in chapter1_text
    assert "Посторонняя ссылка" in chapter1_text
    for expected in (
        "Введение первой части:",
        "Проверка статических типов",
        "Текст раздела про статические типы.",
        "Подзаголовок с кодом",
        "Текст второго раздела первой части.",
    ):
        assert expected in chapter1_text
    hrefs = chapter1.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://example.org/other-nav" in hrefs
    assert "https://example.org/ts-docs" in hrefs
    assert not any("70000" in href for href in hrefs)


def test_habr_part1_empty_repeated_nav_list_is_removed() -> None:
    # Опустевший повторный список в части 1 удаляется вместе с подписью,
    # а оглавление и остальной текст остаются.
    repeated = (
        "          <h3>Другие части:</h3><br/>\n"
        "          <ul>\n"
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n"
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a></li>\n"
        "          </ul><br/>\n"
    )
    part1_html = insert_after_nav_list(load_fixture("habr_part1.html"), repeated)
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter1 = top_sections(root)[0]
    chapter1_text = normalize_text("".join(chapter1.itertext()))
    assert internal_hrefs(chapter1) == ["#part-1", "#part-2", "#part-3"]
    assert "Другие части" not in chapter1_text
    assert chapter1_text.count("Часть 2. Типы на каждый день") == 1
    assert chapter1_text.count("Часть 3. Сужение типов") == 1
    assert "Введение первой части:" in chapter1_text
    assert "Текст второго раздела первой части." in chapter1_text


def test_habr_part1_repeated_nav_list_ignores_empty_wrapper_for_punctuation() -> None:
    # Пустая исходная обёртка не становится маркером удалённой ссылки и не
    # затрагивает намеренные скобки в постороннем пункте повторного списка.
    repeated = (
        "          <p>Другие части:</p>\n"
        "          <ul>\n"
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n"
        "            <li>Посторонний пункт (<strong></strong>) и (»</li>\n"
        "          </ul>\n"
    )
    part1_html = insert_after_nav_list(load_fixture("habr_part1.html"), repeated)
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700001": part1_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter1 = top_sections(root)[0]
    chapter1_text = normalize_text("".join(chapter1.itertext()))
    assert internal_hrefs(chapter1) == ["#part-1", "#part-2", "#part-3"]
    assert "Другие части" in chapter1_text
    assert "Посторонний пункт () и (»" in chapter1_text
    assert chapter1_text.count("Часть 2. Типы на каждый день") == 1
    hrefs = chapter1.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert not any("70000" in href for href in hrefs)


def test_habr_repeated_nav_list_cleans_sequential_chapter_links() -> None:
    # Последовательные удалённые ссылки с разделителями не оставляют
    # пустых скобок или висящих запятых; соседний текст сохраняется.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Списки ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>).</li>\n"
        "            <li>До "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>. После</li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "Списки." in chapter3_text
    assert "До. После" in chapter3_text
    for artifact in ("Списки (", "(,", ", .", ",.", "()", "До ,", "До ."):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_handles_adjacent_links_and_balanced_brackets() -> None:
    # Смежные удалённые ссылки без разделителя схлопываются, а скобка,
    # обрамляющая удалённую ссылку с выжившим словом, сохраняет баланс.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Смежные ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>"
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>, B)</li>\n"
        "            <li>Соседние ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, B)</li>\n"
        "            <li>Без скобки ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>"
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>, C</li>\n"
        "            <li>Вложенные ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, B (C)</li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "Смежные (B)" in chapter3_text
    assert "Соседние (B)" in chapter3_text
    assert "Без скобки C" in chapter3_text
    assert "Вложенные B (C)" in chapter3_text
    for artifact in (
        "Смежные (, B",
        "Соседние (, B",
        "Смежные B)",
        "Соседние B)",
        "Без скобки (",
        "Вложенные (",
        "(,",
    ):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_render_book_fb2_chapter_without_headings_starts_with_date() -> None:
    chapter = Article(
        title="Глава без заголовков",
        author="Автор",
        published=date(2021, 5, 29),
        published_text="",
        lang="ru",
        genre="",
        source_url=PART2_URL,
        annotation=None,
        blocks=[Paragraph(inlines=[Text("Текст главы")])],
    )
    book = Book(
        title="Книга",
        authors=["Автор"],
        lang="ru",
        genre="",
        source_url=PART1_URL,
        chapters=[chapter],
    )
    xml = render_book_fb2(book, document_date=date(2026, 1, 2))
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    section = top_sections(root)[0]
    paragraphs = section.xpath("./fb:p", namespaces=NS)
    assert paragraphs
    assert normalize_text("".join(paragraphs[0].itertext())) == "29 мая 2021"
    assert normalize_text("".join(paragraphs[1].itertext())) == "Текст главы"


def test_habr_repeated_nav_list_cleans_whitespace_around_removed_links() -> None:
    # Табы и переносы строк в исходном HTML не мешают очистке границ
    # удалённых ссылок и не оставляют лишних разделителей.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Пробелы\n\t("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>,\n\t"
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>\n\t).\n\tПосле</li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "Пробелы. После" in chapter3_text
    for artifact in ("Пробелы .", "(,", ", .", ",.", "()"):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_preserves_whitespace_after_removed_brackets() -> None:
    # Пробел, таб и перенос строки после закрывающей скобки разделяют слова
    # выжившего текста; хвостовой разделитель после последней ссылки закрыт.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Пробел ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>) следом</li>\n"
        "            <li>Цифра ("
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>) 5</li>\n"
        "            <li>Таб ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>)\tследом</li>\n"
        "            <li>Перенос ("
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>)\n\tследом</li>\n"
        "            <li>Хвост ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>,)</li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    for expected in (
        "Пробел следом",
        "Цифра 5",
        "Таб следом",
        "Перенос следом",
        "Хвост",
    ):
        assert expected in chapter3_text
    for artifact in (
        "Пробелследом",
        "Цифра5",
        "Табследом",
        "Переносследом",
        "(,)",
        "Хвост (",
    ):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_removes_opener_without_closing_bracket() -> None:
    # Хвостовой разделитель без закрывающей скобки не оставляет пустую
    # открывающую скобку; конец строки после ссылок тоже очищается.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Хвост ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>, </li>\n"
        "            <li>Конец ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "Хвост" in chapter3_text
    assert "Конец" in chapter3_text
    for artifact in (
        "Хвост (",
        "Хвост ,",
        "Конец (",
        "(,",
        ", )",
    ):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_keeps_opener_and_word_before_removed_link() -> None:
    # Выжившее слово между открывающей скобкой и удалённой ссылкой
    # сохраняет скобку и слово; очищается только хвостовой разделитель.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>A (word "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, </li>\n"
        "            <li>B (word "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a></li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "A (word" in chapter3_text
    assert "B (word" in chapter3_text
    assert "A word" not in chapter3_text
    assert "B word" not in chapter3_text
    assert "A (word ," not in chapter3_text
    assert "B (word ," not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_cleans_tail_separator_after_removed_links() -> None:
    # Если скобка обрамляла только удалённые ссылки, она исчезает вместе с
    # остаточным разделителем, а выжившие слова разделяются пробелом.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>А ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>, В</li>\n"
        "            <li>Б ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>) В</li>\n"
        "            <li>Г ("
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>, </li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "А В" in chapter3_text
    assert "Б В" in chapter3_text
    assert "Г" in chapter3_text
    for artifact in ("А (", "Б (", "Г (", "(,", ", В", "( В"):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_keeps_word_before_tail_separator() -> None:
    # Выжившее слово внутри скобки сохраняет и скобку, и слово, даже если
    # после удалённых ссылок остался хвостовой разделитель.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>А (word "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a>, "
        '<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a>, </li>\n"
        "            <li>Б (word "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3_text = normalize_text("".join(top_sections(root)[2].itertext()))
    assert "А (word" in chapter3_text
    assert "Б (word" in chapter3_text
    for artifact in ("А word", "Б word", "(word ,", "(word,"):
        assert artifact not in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text


def test_habr_repeated_nav_list_removes_h3_caption_with_list() -> None:
    # Подпись "Другие части" в h3 из частей 2+ удаляется вместе с
    # опустевшим навигационным списком; остальной текст сохраняется.
    part2_html = load_fixture("habr_part2.html").replace(
        "<p>Другие части:</p>", "<h3>Другие части:</h3>", 1
    )
    assert "<h3>Другие части:</h3>" in part2_html
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700002": part2_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter2 = top_sections(root)[1]
    chapter2_text = normalize_text("".join(chapter2.itertext()))
    assert "Другие части" not in chapter2_text
    assert "Часть 1. Основы" not in chapter2_text
    assert "Часть 3. Сужение типов" not in chapter2_text
    for expected in (
        "Мы продолжаем серию публикаций перевода",
        "Обратите внимание",
        "Уникальный текст второй части.",
        "Текст про примитивы string и number.",
        "Текст про массивы и MDN.",
    ):
        assert expected in chapter2_text
    chapter2_hrefs = chapter2.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://developer.mozilla.org/ru/docs/Web/JavaScript" in chapter2_hrefs
    assert not any("70000" in href for href in chapter2_hrefs)


def test_habr_repeated_nav_list_preserves_unrelated_punctuation() -> None:
    # Очистка пунктуации касается только места удалённой ссылки: пробел
    # перед знаком и непарное "(»" в остальном тексте пункта сохраняются.
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">Часть 2. Типы на каждый день</a></li>\n',
        "            <li>Намеренный текст с пробелом . и сочетание (» "
        '<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n",
        1,
    )
    records: list[str] = []
    with make_client(
        make_habr_handler(records, overrides={"700003": part3_html})
    ) as client:
        xml = html_to_fb2(PART1_URL, client=client)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    chapter3 = top_sections(root)[2]
    chapter3_text = normalize_text("".join(chapter3.itertext()))
    assert "Намеренный текст с пробелом . и сочетание (»" in chapter3_text
    assert "Уникальный текст третьей части." in chapter3_text
    assert "Текст про тип never." in chapter3_text
    assert not any(
        "700002" in href
        for href in chapter3.xpath(".//fb:a/@xlink:href", namespaces=NS)
    )


def test_habr_repeated_nav_list_keeps_spacing_and_brackets_before_surviving_inlines() -> None:
    from html2fb2.extract import (
        _ChapterIndex,
        _article_key,
        _strip_navigation_list,
    )
    from html2fb2.model import ListBlock

    part2_label = "Часть 2. Типы на каждый день"
    part3_label = "Часть 3. Сужение типов"
    repeated_items = (
        '            <li>До <a href="https://habr.com/ru/company/macloud/blog/700002/">'
        f"{part2_label}</a>, "
        '<a href="https://example.org/ext-link">Ссылка</a></li>\n'
        '            <li>A (<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        f"{part2_label}</a>, "
        '<a href="https://example.org/ext-link">Ссылка</a>)</li>\n'
        '            <li>До <a href="https://habr.com/ru/company/macloud/blog/700003/">'
        f"{part3_label}</a>, <strong>Жирный</strong></li>\n"
        '            <li>A (<a href="https://habr.com/ru/company/macloud/blog/700003/">'
        f"{part3_label}</a>, <strong>Жирный</strong>)</li>\n"
        '            <li>До <a href="https://habr.com/ru/company/macloud/blog/700002/">'
        f"{part2_label}</a>, Текст</li>\n"
        '            <li>A (<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        f"{part2_label}</a>, Текст)</li>\n"
        '            <li>Пусто (<a href="https://habr.com/ru/company/macloud/blog/700002/">'
        f"{part2_label}</a>, )</li>\n"
    )
    part3_html = load_fixture("habr_part3.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">'
        f"{part2_label}</a></li>\n",
        repeated_items,
        1,
    )
    assert repeated_items in part3_html

    article = extract_article(part3_html, PART3_URL)
    chapter_index = _ChapterIndex(
        by_part={
            chapter.part: _article_key(chapter.blog, chapter.article_id)
            for chapter in article.chapters
        },
        article_keys=frozenset(
            _article_key(chapter.blog, chapter.article_id)
            for chapter in article.chapters
        ),
    )
    nav_blocks = [
        block for block in article.blocks if isinstance(block, ListBlock)
    ]
    assert len(nav_blocks) == 1
    stripped = _strip_navigation_list(nav_blocks[0], chapter_index)
    assert stripped is not None
    rendered = [
        _review_inline_rendered_text(item.inlines) for item in stripped.items
    ]
    assert rendered == [
        "До Ссылка",
        "A (Ссылка)",
        "До Жирный",
        "A (Жирный)",
        "До, Текст",
        "A (Текст)",
        "Пусто",
    ]


def test_habr_book_repeated_nav_images_are_embedded_and_image_only_item_kept() -> None:
    image_a = "https://habrastorage.org/i/test-review-0022.png"
    image_b = "https://habrastorage.org/i/test-review-0022b.png"
    png = (FIXTURES / "img_small.png").read_bytes()
    part2_html = load_fixture("habr_part2.html").replace(
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700001/">'
        "Часть 1. Основы</a></li>\n"
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700002/">'
        "Часть 2. Типы на каждый день</a></li>\n"
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700003/">'
        "Часть 3. Сужение типов</a></li>\n",
        '            <li><a href="https://habr.com/ru/company/macloud/blog/700001/">'
        "Часть 1. Основы</a></li>\n"
        f'            <li><img src="{image_a}" alt="иконка"> Примечание к схеме</li>\n'
        f'            <li><img src="{image_b}" alt="только иконка"></li>\n',
        1,
    )
    assert part2_html != load_fixture("habr_part2.html")
    records: list[str] = []
    base_handler = make_habr_handler(records, overrides={"700002": part2_html})

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in (image_a, image_b):
            records.append(url)
            return httpx.Response(
                200,
                content=png,
                headers={"content-type": "image/png"},
                request=request,
            )
        return base_handler(request)

    with make_client(handler) as client:
        xml = html_to_fb2(PART1_URL, client=client, images=True)

    validate_against_xsd(xml)
    assert _review_reference_errors(xml) == []
    root = parse_fb2(xml)
    chapter2 = top_sections(root)[1]
    chapter2_text = normalize_text("".join(chapter2.itertext()))
    assert "Примечание к схеме" in chapter2_text
    assert "Часть 1. Основы" not in chapter2_text
    images = chapter2.xpath(".//fb:image", namespaces=NS)
    assert [image.get("alt") for image in images] == [
        "иконка",
        "только иконка",
    ]
    binaries = root.xpath("./fb:binary", namespaces=NS)
    assert len(binaries) == 2
    assert all(binary.get("content-type") == "image/png" for binary in binaries)
    assert all(binary.text for binary in binaries)
    assert image_a in records
    assert image_b in records


def _review_inline_rendered_text(nodes) -> str:
    from html2fb2.model import Image, Text

    parts: list[str] = []
    for node in nodes:
        if isinstance(node, Text):
            parts.append(node.text)
        elif isinstance(node, Image):
            parts.append(node.alt)
        else:
            children = getattr(node, "children", None)
            if children is not None:
                parts.append(_review_inline_rendered_text(children))
    return "".join(parts)


def _review_reference_errors(xml: str) -> list[str]:
    import importlib.util

    script = (
        ROOT
        / ".opencode"
        / "skills"
        / "fb-skill"
        / "scripts"
        / "validate_fb2.py"
    )
    spec = importlib.util.spec_from_file_location(
        "validate_fb2_habr_review_0022", script
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = etree.ElementTree(parse_fb2(xml))
    return module.check_references(tree)
