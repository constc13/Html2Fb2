from __future__ import annotations

import base64
import difflib
import re
from datetime import date
from html import escape as html_escape
from pathlib import Path

import pytest
from lxml import etree

from html2fb2.convert import (
    ExtractionError,
    TableBlock,
    extract_article,
    render_fb2,
)
from html2fb2.model import Article, CodeBlock, Paragraph, Text
from html2fb2.settings import (
    FB2_NS,
    NEUTRAL_AUTHOR,
    TABLE_MAX_SPAN,
    TABLE_MAX_WIDTH,
    XLINK_NS,
)

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
XSD_PATH = ROOT / ".opencode" / "skills" / "fb-skill" / "references" / "fb21.xsd"
XLINK_XSD_PATH = XSD_PATH.with_name("xlink.xsd")
NS = {"fb": FB2_NS, "xlink": XLINK_NS}

PYTEX_URL = (
    "https://pytex.school/blog/agent-ready-repository"
    "?utm_source=telegram&utm_medium=social&utm_campaign=regular"
)

EXPECTED_CODE_BLOCKS = [
    "Установи для текущего проекта скиллы:\n\n"
    "- ponytail-audit\n"
    "- agent-ready-repo\n"
    "- grill-with-docs\n"
    "- to-spec\n"
    "- to-tickets\n"
    "- implement-spec\n"
    "- code-review\n\n"
    "Используй свой штатный способ установки. Если не находишь скилл или видишь "
    "несколько одноимённых, уточни источник у меня.",
    "Запусти skill ponytail-audit для текущего репозитория.",
    "Используй skill agent-ready-repo. Репозиторий пустой.\n\n"
    "Если стек ещё не понятен, уточни его у меня. Предложи короткий AGENTS.md "
    "с правилами для первых задач и одну понятную команду для проверки изменений. "
    "Покажи, что нужно добавить сейчас и что может подождать. Файлы пока не меняй.",
    "Используй skill agent-ready-repo. В репозитории уже есть код.\n\n"
    "Проверь AGENTS.md, документацию и существующие команды проверки. Покажи до трёх "
    "проблем, из-за которых агенту сложнее работать по правилам проекта, и объясни, "
    "как проверить, что предлагаемые изменения помогли. Пока не меняй файлы и не "
    "создавай задачи.",
    "Используй skill grill-with-docs.\n\n[Вставь сюда описание текущей задачи или фичи.]",
    "repository/\n"
    "├── AGENTS.md                # правила проекта и команды проверки\n"
    "└── docs/\n"
    "    ├── GLOSSARY.md          # термины проекта\n"
    "    └── adr/\n"
    "        └── 0001-example.md  # архитектурное решение",
    "Используй skill grill-with-docs, чтобы спланировать реализацию фичи.\n\n"
    "[Вставь сюда своё ТЗ: что должно поменяться для пользователя и по каким признакам "
    "будет понятно, что задача готова. Добавь ссылки на задачу, нужные файлы или "
    "известные ограничения, если они есть.]\n\n"
    "Код пока не пиши. Сначала согласуем план.",
    "Используй skill code-review. Проверь дифф [ветка или PR].\n"
    "Спека — [ссылка или текст].\n\n"
    "Сверь изменения со спекой, правилами и стандартами из AGENTS.md и применимыми ADR. "
    "Для каждой находки укажи файл и строку, сценарий, в котором проявится проблема, "
    "и её серьёзность. Если существенных находок нет, так и скажи. Код не меняй.",
]

EXPECTED_LINKS = [
    ("https://solvit.space/", "Солвите"),
    (
        "https://github.com/DietrichGebert/ponytail/tree/main/skills/ponytail-audit",
        "ponytail-audit",
    ),
    (
        "https://github.com/mblode/agent-skills/tree/main/skills/agent-ready-repo",
        "agent-ready-repo",
    ),
    ("https://github.com/mattpocock/skills", "репозитория Мэтта Покока"),
    ("https://github.com/rtk-ai/rtk", "RTK"),
    (
        "https://github.com/mattpocock/skills/tree/main/skills/engineering/code-review",
        "code-review",
    ),
]

def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def parse_fb2(xml: str) -> etree._Element:
    return etree.fromstring(xml.encode("utf-8"))


def normalize_text(text: str) -> str:
    return " ".join(text.split())


def restore_leading_pad(line: str) -> str:
    """Map a leading run of the visible filler U+00B7 back to spaces."""
    pad = len(line) - len(line.lstrip("\u00b7"))
    return " " * pad + line[pad:]


def restore_line_leading_pads(text: str) -> str:
    """Same mapping applied to every physical line of a raw text run.

    Pretty-print indentation may precede the filler at a line start, so the
    run is detected after optional horizontal whitespace.
    """
    return re.sub(
        "(?m)^([ \t]*)(\u00b7+)",
        lambda match: match.group(1) + " " * len(match.group(2)),
        text,
    )


def poem_stanzas(poem: etree._Element) -> list[list[str]]:
    stanzas: list[list[str]] = []
    for stanza in poem.findall("fb:stanza", NS):
        lines: list[str] = []
        for verse in stanza.findall("fb:v", NS):
            code = verse.find("fb:code", NS)
            lines.append(
                code.text or ""
                if code is not None and len(verse) == 1 and not verse.text and not code.tail
                else "".join(verse.itertext())
            )
        stanzas.append(lines)
    return stanzas


def fb2_poem_lines(root: etree._Element) -> list[str]:
    return [
        line
        for poem in root.xpath(".//fb:poem", namespaces=NS)
        for stanza in poem_stanzas(poem)
        for line in stanza
    ]


def fb2_body_block_lines(root: etree._Element) -> list[str]:
    body = root.find("fb:body", NS)
    assert body is not None
    lines: list[str] = []
    title = body.find("fb:title", NS)
    if title is not None:
        lines.append(normalize_text("".join(title.itertext())))
    for section in body.findall("fb:section", NS):
        section_title = section.find("fb:title", NS)
        if section_title is not None:
            lines.append(normalize_text("".join(section_title.itertext())))
        code_lines: list[str] = []

        def flush_code_lines() -> None:
            if code_lines:
                lines.append(normalize_text(" ".join(code_lines)))
                code_lines.clear()

        for child in section:
            if not isinstance(child.tag, str):
                continue
            local_name = etree.QName(child).localname
            if local_name == "empty-line":
                continue
            if local_name == "poem":
                for stanza in poem_stanzas(child):
                    code_lines.extend(restore_leading_pad(line) for line in stanza)
                continue
            if local_name == "p":
                code = child.find("fb:code", NS)
                if (
                    code is not None
                    and len(child) == 1
                    and not child.text
                    and not code.tail
                ):
                    code_lines.append(restore_leading_pad(code.text or ""))
                    continue
            flush_code_lines()
            if local_name in ("p", "subtitle"):
                text = normalize_text("".join(child.itertext()))
                if text:
                    lines.append(text)
        flush_code_lines()
    return lines


def fb2_code_block_texts(root: etree._Element) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            blocks.append("\n".join(current))
            current.clear()

    def walk(element: etree._Element) -> None:
        for child in element:
            if not isinstance(child.tag, str):
                continue
            local_name = etree.QName(child).localname
            if local_name == "empty-line":
                if current:
                    current.append("")
            elif local_name == "p":
                code = child.find("fb:code", NS)
                if (
                    code is not None
                    and len(child) == 1
                    and not child.text
                    and not code.tail
                ):
                    current.append(restore_leading_pad(code.text or ""))
                else:
                    flush()
            elif local_name == "poem":
                flush()
                poem_lines: list[str] = []
                for stanza_index, stanza in enumerate(poem_stanzas(child)):
                    if stanza_index:
                        poem_lines.append("")
                    poem_lines.extend(
                        restore_leading_pad(line) for line in stanza
                    )
                if poem_lines:
                    blocks.append("\n".join(poem_lines))
            else:
                flush()
                walk(child)
                if local_name == "section":
                    flush()

    walk(root)
    flush()
    return blocks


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


@pytest.fixture(scope="module")
def pytex_html() -> str:
    return load_fixture("pytex_article.html")


@pytest.fixture(scope="module")
def pytex_article(pytex_html: str):
    return extract_article(pytex_html, PYTEX_URL)


@pytest.fixture(scope="module")
def pytex_xml(pytex_article) -> str:
    return render_fb2(pytex_article)


@pytest.fixture(scope="module")
def pytex_root(pytex_xml: str) -> etree._Element:
    return parse_fb2(pytex_xml)


@pytest.fixture(scope="module")
def semantic_html() -> str:
    return load_fixture("semantic_article.html")


@pytest.fixture(scope="module")
def semantic_article(semantic_html: str):
    return extract_article(semantic_html, "https://example.com/blog/release-process?utm=x")


@pytest.fixture(scope="module")
def semantic_xml(semantic_article) -> str:
    return render_fb2(semantic_article)


@pytest.fixture(scope="module")
def semantic_root(semantic_xml: str) -> etree._Element:
    return parse_fb2(semantic_xml)


# ---------------------------------------------------------------------------
# Pytex fixture extraction


def test_pytex_metadata(pytex_article) -> None:
    assert pytex_article.title == "Подготовка репозитория к агентской разработке"
    assert pytex_article.author == "Артём Шумейко"
    assert pytex_article.published == date(2026, 12, 14)
    assert pytex_article.published_text == "14 декабря 2026"
    assert pytex_article.lang == "ru"
    assert pytex_article.genre == "comp_programming"
    assert pytex_article.source_url == "https://pytex.school/blog/agent-ready-repository"
    assert pytex_article.annotation == (
        "Как подготовить репозиторий к работе с агентами, поручить им фичу "
        "и проверить изменения перед ревью."
    )


def test_pytex_sections_in_fb2(pytex_root) -> None:
    sections = pytex_root.xpath("./fb:body/fb:section", namespaces=NS)
    assert len(sections) == 5
    assert sections[0].find("fb:title", namespaces=NS) is None
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections[1:]
    ]
    assert titles == [
        "1. Подготовка репозитория",
        "2. Разработка новой функциональности",
        "3. Код-ревью и работа над ошибками",
        "Главная мысль",
    ]
    body_title = normalize_text(
        "".join(pytex_root.xpath("./fb:body/fb:title//text()", namespaces=NS))
    )
    assert body_title == "Подготовка репозитория к агентской разработке"
    for section in sections:
        assert section.findall("fb:section", namespaces=NS) == []
        assert section.find("fb:p", namespaces=NS) is not None or section.find(
            "fb:subtitle", namespaces=NS
        ) is not None


def test_pytex_fb2_xml_and_metadata(pytex_xml: str, pytex_root) -> None:
    assert pytex_xml.startswith('<?xml version="1.0" encoding="utf-8"?>\n')
    assert pytex_root.tag == f"{{{FB2_NS}}}FictionBook"
    assert pytex_root.nsmap[None] == FB2_NS
    assert pytex_root.nsmap["xlink"] == XLINK_NS
    assert 'xmlns:xlink="http://www.w3.org/1999/xlink"' in pytex_xml

    assert pytex_root.xpath("string(./fb:description/fb:title-info/fb:genre)", namespaces=NS) == (
        "comp_programming"
    )
    assert pytex_root.xpath(
        "string(./fb:description/fb:title-info/fb:author/fb:first-name)", namespaces=NS
    ) == "Артём"
    assert pytex_root.xpath(
        "string(./fb:description/fb:title-info/fb:author/fb:last-name)", namespaces=NS
    ) == "Шумейко"
    assert pytex_root.xpath(
        "string(./fb:description/fb:title-info/fb:book-title)", namespaces=NS
    ) == "Подготовка репозитория к агентской разработке"
    date_element = pytex_root.find("./fb:description/fb:title-info/fb:date", namespaces=NS)
    assert date_element is not None
    assert date_element.get("value") == "2026-12-14"
    assert date_element.text == "14 декабря 2026"
    assert pytex_root.xpath("string(./fb:description/fb:title-info/fb:lang)", namespaces=NS) == "ru"
    assert "Как подготовить репозиторий к работе с агентами" in pytex_root.xpath(
        "string(./fb:description/fb:title-info/fb:annotation)", namespaces=NS
    )

    doc_info = pytex_root.find("./fb:description/fb:document-info", namespaces=NS)
    assert doc_info is not None
    assert doc_info.find("fb:author", namespaces=NS) is not None
    doc_date = doc_info.find("fb:date", namespaces=NS)
    assert doc_date is not None and doc_date.text == date.today().isoformat()
    assert doc_info.findtext("fb:src-url", namespaces=NS) == (
        "https://pytex.school/blog/agent-ready-repository"
    )
    assert doc_info.findtext("fb:id", namespaces=NS)
    assert doc_info.findtext("fb:version", namespaces=NS) == "1.0"


def test_pytex_preserves_prompt_code_blocks(pytex_root) -> None:
    code_elements = pytex_root.xpath(".//fb:body//fb:poem//fb:code", namespaces=NS)
    assert code_elements
    assert all("\n" not in (code.text or "") for code in code_elements)
    code_blocks = fb2_code_block_texts(pytex_root)
    assert code_blocks == EXPECTED_CODE_BLOCKS
    assert len(code_blocks) == 8
    for block in code_blocks:
        assert "nominify" not in block


def test_pytex_preserves_prompt_titles_as_subtitles(pytex_root) -> None:
    subtitles = [
        "".join(element.itertext())
        for element in pytex_root.xpath(".//fb:body//fb:subtitle", namespaces=NS)
    ]
    assert subtitles == [
        "Сначала установи скиллы. Скопируй промпт ниже и отправь его своему агенту.",
        "Промпт для установки скиллов",
        "Проверка существующего репозитория",
        "Промпт для проверки кода",
        "Подготовка репозитория к работе с агентом",
        "Промпт для пустого репозитория",
        "Промпт для существующего репозитория",
        "Передача знаний о проекте",
        "Промпт для grill-with-docs",
        "Пример структуры файлов",
        "Пометки о костылях",
        "Инструкции для нескольких репозиториев",
        "Промпт для планирования реализации фичи",
        "Промпт для независимого ревью",
    ]
    heading_subtitles = [
        element
        for element in pytex_root.xpath(".//fb:body//fb:subtitle", namespaces=NS)
        if element.find("fb:strong", namespaces=NS) is not None
        and element.find("fb:strong", namespaces=NS).text == "Проверка существующего репозитория"
    ]
    assert len(heading_subtitles) == 1


def test_pytex_preserves_links(pytex_root, pytex_xml: str) -> None:
    links = pytex_root.xpath(".//fb:body//fb:a", namespaces=NS)
    actual = [
        (link.get(f"{{{XLINK_NS}}}href"), "".join(link.itertext()))
        for link in links
    ]
    assert actual == EXPECTED_LINKS
    assert "xlink:href=" in pytex_xml
    # Links must not be nested inside each other.
    for link in links:
        assert link.xpath(".//fb:a", namespaces=NS) == []


def test_pytex_link_punctuation_stays_outside_anchor(pytex_root) -> None:
    first_paragraph = pytex_root.xpath("./fb:body/fb:section[1]/fb:p[1]", namespaces=NS)[0]
    text = "".join(first_paragraph.itertext())
    assert "на Солвите, моём" in text
    link = first_paragraph.find("fb:a", namespaces=NS)
    assert link is not None and link.text == "Солвите"
    assert link.tail is not None and link.tail.startswith(", моём")


def test_pytex_preserves_inline_formatting(pytex_root) -> None:
    strong_texts = [
        normalize_text("".join(element.itertext()))
        for element in pytex_root.xpath(".//fb:body//fb:strong", namespaces=NS)
    ]
    for expected in (
        "Проверка существующего репозитория",
        "Подготовка репозитория к работе с агентом",
        "Передача знаний о проекте",
        "AGENTS.md",
        "ADR",
        "grill-with-docs",
        "to-spec",
        "to-tickets",
        "implement-spec",
        "Пометки о костылях",
        "Инструкции для нескольких репозиториев",
    ):
        assert expected in strong_texts
    glossary_paragraph = [
        paragraph
        for paragraph in pytex_root.xpath(".//fb:body//fb:p", namespaces=NS)
        if normalize_text("".join(paragraph.itertext())).startswith("Глоссарий пригодится")
    ]
    assert len(glossary_paragraph) == 1
    paragraph_text = normalize_text("".join(glossary_paragraph[0].itertext()))
    assert paragraph_text.startswith("Глоссарий пригодится, чтобы агент говорил с командой")
    assert "в ADR записывай" in paragraph_text
    assert "скилл grill-with-docs из репозитория Мэтта Покока" in paragraph_text
    assert glossary_paragraph[0].find("fb:strong", namespaces=NS).text == "Глоссарий"


def test_pytex_excludes_navigation_footer_cta_and_media(pytex_xml: str, pytex_root) -> None:
    full_text = "".join(pytex_root.itertext())
    forbidden = [
        "Обучение",
        "Корпоративным клиентам",
        "Отзывы",
        "Наши курсы",
        "Меню",
        "Pytex",
        "Публичная оферта",
        "Политика обработки персональных данных",
        "ИНН",
        "ОГРНИП",
        "©",
        "Курсы для разработчиков",
        "Посмотреть курсы",
        "Senior Backend engineer",
        "Ex-Самокат",
        "Опубликовано",
        "nominify",
        "Рекламный",
    ]
    for fragment in forbidden:
        assert fragment not in full_text, f"boilerplate leaked into FB2: {fragment!r}"
    # The body must not contain navigation/footer/promo paragraphs.
    body_text = "".join(pytex_root.xpath("./fb:body//text()", namespaces=NS))
    for fragment in ("Обучение", "Публичная оферта", "Курсы для разработчиков", "Опубликовано"):
        assert fragment not in body_text
    assert pytex_root.xpath(".//fb:image | .//fb:binary | .//fb:img", namespaces=NS) == []
    assert "<img" not in pytex_xml


def test_pytex_text_matches_expected_fixture(pytex_root) -> None:
    expected = [
        line.strip()
        for line in load_fixture("pytex_article_expected.txt").splitlines()
        if line.strip()
    ]
    actual = fb2_body_block_lines(pytex_root)
    diff = list(
        difflib.unified_diff(
            expected,
            actual,
            fromfile="expected fixture",
            tofile="actual FB2 body",
            lineterm="",
        )
    )
    assert not diff, "FB2 body text differs from the fixture expectation:\n" + "\n".join(
        diff
    )
    expected_full = normalize_text(" ".join(expected))
    actual_full = normalize_text(
        restore_line_leading_pads(
            "".join(pytex_root.xpath("./fb:body//text()", namespaces=NS))
        )
    )
    assert actual_full == expected_full
    # Intro text is not duplicated in metadata or annotation.
    assert (
        normalize_text("".join(pytex_root.itertext())).count(
            "Промпты ниже можно использовать сразу."
        )
        == 1
    )


def test_pytex_fb2_valid_against_xsd(pytex_xml: str) -> None:
    validate_against_xsd(pytex_xml)


@pytest.mark.parametrize("wrapper", ["main", "article"])
def test_tilda_extraction_wins_over_semantic_wrapper(
    pytex_html: str, wrapper: str
) -> None:
    wrapped = pytex_html.replace("<body>", f"<body><{wrapper}>", 1).replace(
        "</body>", f"</{wrapper}></body>", 1
    )
    article = extract_article(wrapped, PYTEX_URL)
    assert article.title == "Подготовка репозитория к агентской разработке"
    assert article.author == "Артём Шумейко"
    assert article.published == date(2026, 12, 14)
    assert article.published_text == "14 декабря 2026"

    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    full_text = normalize_text("".join(root.itertext()))
    for forbidden in (
        "Обучение",
        "Корпоративным клиентам",
        "Наши курсы",
        "Меню",
        "Публичная оферта",
        "ИНН",
        "ОГРНИП",
        "©",
        "Курсы для разработчиков",
        "Посмотреть курсы",
        "Senior Backend engineer",
        "nominify",
    ):
        assert forbidden not in full_text, f"boilerplate leaked into FB2: {forbidden!r}"
    assert "Промпт для независимого ревью" in full_text


# ---------------------------------------------------------------------------
# Generic semantic article extraction


def test_semantic_article_metadata(semantic_article) -> None:
    assert semantic_article.title == "Как устроить релизный процесс"
    assert semantic_article.author == "Иван Петров"
    assert semantic_article.published == date(2025, 3, 2)
    assert semantic_article.published_text == "2 марта 2025"
    assert semantic_article.lang == "ru"
    assert semantic_article.genre == "comp_programming"
    assert semantic_article.source_url == "https://example.com/blog/release-process"
    assert semantic_article.annotation == "Краткое описание статьи о релизном процессе."


def test_semantic_article_without_author_and_date_uses_neutral_author() -> None:
    html = (
        "<html lang='ru'><head><title>Заметка</title></head>"
        "<body><main><article><h1>Заметка</h1>"
        "<p>Текст заметки без автора и даты.</p>"
        "</article></main></body></html>"
    )
    article = extract_article(html, "https://example.com/note")
    assert article.title == "Заметка"
    assert article.author == ""
    assert article.published is None
    assert article.published_text == ""

    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    title_author = root.find("./fb:description/fb:title-info/fb:author", namespaces=NS)
    assert title_author is not None
    assert normalize_text("".join(title_author.itertext())) == NEUTRAL_AUTHOR
    assert root.find("./fb:description/fb:title-info/fb:date", namespaces=NS) is None
    doc_date = root.find("./fb:description/fb:document-info/fb:date", namespaces=NS)
    assert doc_date is not None
    assert doc_date.text == date.today().isoformat()
    assert doc_date.get("value") == date.today().isoformat()
    full_text = normalize_text("".join(root.itertext()))
    assert "Артём Шумейко" not in full_text
    assert "2026-12-14" not in full_text
    assert "14 декабря 2026" not in full_text
    assert "Текст заметки без автора и даты." in full_text


def test_render_fb2_document_date_is_creation_date(semantic_article) -> None:
    xml = render_fb2(semantic_article, document_date=date(2026, 1, 2))
    root = parse_fb2(xml)
    title_date = root.find("./fb:description/fb:title-info/fb:date", namespaces=NS)
    assert title_date is not None
    assert title_date.get("value") == "2025-03-02"
    assert title_date.text == "2 марта 2025"
    doc_date = root.find("./fb:description/fb:document-info/fb:date", namespaces=NS)
    assert doc_date is not None
    assert doc_date.get("value") == "2026-01-02"
    assert doc_date.text == "2026-01-02"


def test_semantic_article_structure_and_inline_markup(semantic_xml: str, semantic_root) -> None:
    assert semantic_root.tag == f"{{{FB2_NS}}}FictionBook"
    sections = semantic_root.xpath("./fb:body/fb:section", namespaces=NS)
    assert [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ] == ["", "Подготовка", "Запуск"]
    intro_section = sections[0]
    assert intro_section.find("fb:title", namespaces=NS) is None

    first_paragraph = intro_section.xpath("./fb:p[1]", namespaces=NS)[0]
    assert first_paragraph.find("fb:strong", namespaces=NS).text == "важным"
    assert first_paragraph.find("fb:emphasis", namespaces=NS).text == "курсивом"
    assert first_paragraph.find("fb:code", namespaces=NS).text == "inline_code()"
    links = first_paragraph.findall("fb:a", namespaces=NS)
    assert [
        (link.get(f"{{{XLINK_NS}}}href"), "".join(link.itertext())) for link in links
    ] == [
        ("https://example.com/spec", "ссылкой на спецификацию"),
        ("https://example.com/relative/path", "относительная ссылка"),
    ]
    # Anchor-only links are kept as text and do not become broken #refs.
    assert "якорь" in "".join(first_paragraph.itertext())
    all_hrefs = semantic_root.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert all(not href.startswith("#") for href in all_hrefs)

    image_text_paragraph = intro_section.xpath("./fb:p[2]", namespaces=NS)[0]
    assert "".join(image_text_paragraph.itertext()) == "Текст до и после картинки."

    first_section = sections[1]
    subtitles = [
        "".join(element.itertext())
        for element in first_section.xpath("./fb:subtitle", namespaces=NS)
    ]
    assert subtitles == ["Проверка окружения"]

    body_paragraphs = [
        "".join(element.itertext()) for element in first_section.xpath("./fb:p", namespaces=NS)
    ]
    assert "• Первый пункт со strong" in body_paragraphs
    assert "• Второй пункт" in body_paragraphs
    assert "  • Вложенный пункт" in body_paragraphs
    assert "3. Третий" in body_paragraphs
    assert "4. Четвёртый с ссылкой" in body_paragraphs
    ordered_link_paragraph = next(
        paragraph
        for paragraph in first_section.xpath("./fb:p", namespaces=NS)
        if "".join(paragraph.itertext()).startswith("4. Четвёртый")
    )
    assert ordered_link_paragraph.find("fb:a", namespaces=NS).get(
        f"{{{XLINK_NS}}}href"
    ) == "https://example.org/list"
    nested_strong_paragraph = next(
        paragraph
        for paragraph in first_section.xpath("./fb:p", namespaces=NS)
        if "".join(paragraph.itertext()) == "• Первый пункт со strong"
    )
    assert nested_strong_paragraph.find("fb:strong", namespaces=NS).text == "strong"

    second_section = sections[2]
    second_poems = second_section.findall("fb:poem", namespaces=NS)
    assert len(second_poems) == 2
    assert poem_stanzas(second_poems[0]) == [
        [
            "def deploy():",
            "\u00b7\u00b7\u00b7\u00b7print(\"go\")",
        ]
    ]
    blockquote_paragraph = second_section.xpath(
        "./fb:p[contains(., 'Цитата с')]", namespaces=NS
    )
    assert len(blockquote_paragraph) == 1
    assert blockquote_paragraph[0].find("fb:emphasis", namespaces=NS).text == "курсивом"
    assert poem_stanzas(second_poems[1]) == [
        [
            "┌──────┬─────┐",
            "│Шаг\u00b7\u00b7\u00b7│Время│",
            "├──────┼─────┤",
            "│Сборка│5 мин│",
            "└──────┴─────┘",
        ]
    ]
    assert second_section.xpath(".//fb:p/fb:code", namespaces=NS) == []
    assert second_section.xpath(".//fb:empty-line", namespaces=NS) == []


def test_semantic_article_excludes_site_chrome(semantic_xml: str, semantic_root) -> None:
    full_text = "".join(semantic_root.itertext())
    for forbidden in (
        "Главное меню сайта",
        "Логотип сайта",
        "Аватар автора",
        "Рекламный блок",
        "Футер статьи",
        "Все права защищены",
        "© 2026",
    ):
        assert forbidden not in full_text
    body_text = normalize_text(
        "".join(semantic_root.xpath("./fb:body//text()", namespaces=NS))
    )
    for forbidden in ("Автор: Иван Петров", "2 марта 2025"):
        assert forbidden not in body_text
    assert semantic_root.xpath(".//fb:image | .//fb:binary | .//fb:img", namespaces=NS) == []


def test_semantic_fb2_valid_against_xsd(semantic_xml: str) -> None:
    validate_against_xsd(semantic_xml)


def test_generic_extraction_keeps_blocks_with_ambiguous_classes() -> None:
    html = (
        "<html><head><title>Статья</title></head><body><main><article>"
        "<h1>Заголовок статьи</h1>"
        "<p>Первый абзац статьи.</p>"
        "<div class='date'>Содержательный блок с классом date.</div>"
        "<p class='share'>Содержательный блок с классом share.</p>"
        "<div class='tags'>Содержательный блок с классом tags.</div>"
        "<nav>Меню сайта</nav>"
        "<footer>Подвал сайта</footer>"
        "<div role='navigation'>Навигация по роли</div>"
        "</article></main></body></html>"
    )
    article = extract_article(html, "https://example.com/article")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    full_text = normalize_text("".join(parse_fb2(xml).itertext()))
    for expected in (
        "Первый абзац статьи.",
        "Содержательный блок с классом date.",
        "Содержательный блок с классом share.",
        "Содержательный блок с классом tags.",
    ):
        assert expected in full_text
    for forbidden in ("Меню сайта", "Подвал сайта", "Навигация по роли"):
        assert forbidden not in full_text


def test_generic_extraction_keeps_content_in_article_header() -> None:
    html = (
        "<html><head><title>Статья</title></head><body><article>"
        "<header><h2>Подзаголовок раздела</h2>"
        "<p>Лид-абзац статьи.</p></header>"
        "<p>Основной текст.</p>"
        "</article></body></html>"
    )
    article = extract_article(html, "https://example.com/article")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert fb2_body_block_lines(root) == [
        "Статья",
        "Подзаголовок раздела",
        "Лид-абзац статьи.",
        "Основной текст.",
    ]


def test_generic_extraction_excludes_service_blocks_but_keeps_ambiguous_classes() -> None:
    html = (
        "<html><head><title>Статья</title></head><body><main><article>"
        "<h1>Заголовок статьи</h1>"
        "<p>Основной текст статьи.</p>"
        "<div class='comments'>Комментарий читателя</div>"
        "<div class='advertisement'>Рекламный блок</div>"
        "<div class='newsletter'>Подпишитесь на рассылку</div>"
        "<div class='breadcrumbs'>Главная / Блог / Статья</div>"
        "<p class='byline'>Автор: Иван Петров</p>"
        "<div class='date'>Содержательный блок с классом date.</div>"
        "<p class='share'>Содержательный блок с классом share.</p>"
        "<div class='tags'>Содержательный блок с классом tags.</div>"
        "</article></main></body></html>"
    )
    article = extract_article(html, "https://example.com/article")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    body_text = normalize_text(
        "".join(root.xpath("./fb:body//text()", namespaces=NS))
    )
    for expected in (
        "Основной текст статьи.",
        "Содержательный блок с классом date.",
        "Содержательный блок с классом share.",
        "Содержательный блок с классом tags.",
    ):
        assert expected in body_text
    for forbidden in (
        "Комментарий читателя",
        "Рекламный блок",
        "Подпишитесь на рассылку",
        "Главная / Блог / Статья",
        "Автор: Иван Петров",
    ):
        assert forbidden not in body_text


@pytest.mark.parametrize(
    ("raw_author", "expected"),
    [
        ("Byron Smith", "Byron Smith"),
        ("By: Jane Smith", "Jane Smith"),
        ("by Jane Smith", "Jane Smith"),
        ("Author: Jane Smith", "Jane Smith"),
        ("Автор: Иван Петров", "Иван Петров"),
        ("Authoritative Guide", "Authoritative Guide"),
    ],
)
def test_author_prefix_requires_word_boundary(
    raw_author: str, expected: str
) -> None:
    html = (
        "<html><head>"
        f'<meta name="author" content="{html_escape(raw_author)}">'
        "</head><body><article><h1>Заголовок</h1>"
        "<p>Текст статьи.</p></article></body></html>"
    )
    article = extract_article(html, "https://example.com/article")
    assert article.author == expected


# ---------------------------------------------------------------------------
# Extraction failures


def test_extract_rejects_page_without_article_container() -> None:
    html = (
        "<html><body><nav>Меню сайта</nav>"
        "<div class='content'><p>Текст вне контейнера статьи.</p></div>"
        "<footer>Подвал сайта</footer></body></html>"
    )
    with pytest.raises(ExtractionError, match="основной контент"):
        extract_article(html, "https://example.com/page")


def test_extract_rejects_article_without_text() -> None:
    html = "<html><body><article><h1>Заголовок</h1><nav>Меню</nav></article></body></html>"
    with pytest.raises(ExtractionError, match="текстового содержимого"):
        extract_article(html, "https://example.com/page")


def test_extract_rejects_article_without_title() -> None:
    html = "<html><body><article><nav>Меню</nav></article></body></html>"
    with pytest.raises(ExtractionError, match="заголовок"):
        extract_article(html, "https://example.com/page")


def test_extract_rejects_tilda_page_without_content() -> None:
    html = (
        "<html><body><div id='allrecords'>"
        "<div class='r t-rec' id='rec1'><nav>Меню</nav></div>"
        "<div class='r t-rec' id='rec2'><div class='t396'>Подвал</div></div>"
        "</div></body></html>"
    )
    with pytest.raises(ExtractionError):
        extract_article(html, "https://example.com/page")


def test_extract_rejects_empty_html() -> None:
    with pytest.raises(ExtractionError, match="пустой"):
        extract_article("   \n", "https://example.com/page")


def test_tilda_fallback_uses_only_content_records() -> None:
    html = (
        "<html><head><title>Статья</title></head><body>"
        "<div id='allrecords'>"
        "<div class='r t-rec' id='rec1'><div class='t-text'><p>Это статья.</p></div></div>"
        "<div class='r t-rec' id='rec2'><div class='t-text'>Опубликовано 14 декабря 2026</div></div>"
        "<div class='r t-rec' id='rec3'><div class='t185'><div class='t-text'>Реклама</div></div></div>"
        "</div></body></html>"
    )
    article = extract_article(html, "https://example.com/article")
    assert article.title == "Статья"
    assert article.published == date(2026, 12, 14)
    assert len(article.blocks) == 1
    assert article.blocks[0].inlines[0].text == "Это статья."


def test_table_spans_and_alignment_render_as_aligned_code_rows() -> None:
    html = (
        "<html><head><title>Table</title></head><body><article><h1>Table</h1>"
        "<table>"
        "<tr><th align='center' colspan='2'>Indicator</th><th>Value</th></tr>"
        "<tr><td rowspan='2'>A</td><td>1</td><td>2</td></tr>"
        "<tr><td>3</td><td>4</td></tr>"
        "</table>"
        "<p>After table.</p></article></body></html>"
    )
    article = extract_article(html, "https://example.com/table")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.xpath("//fb:table", namespaces=NS) == []
    poems = root.xpath("//fb:poem", namespaces=NS)
    assert len(poems) == 1
    assert len(poems[0].findall("fb:stanza", namespaces=NS)) == 1
    assert root.xpath("//fb:p/fb:code", namespaces=NS) == []
    assert root.xpath("//fb:poem//fb:empty-line", namespaces=NS) == []
    table_stanzas = poem_stanzas(poems[0])
    assert len(table_stanzas) == 1
    table_lines = table_stanzas[0]
    assert table_lines == [
        "┌────┬────┬─────┐",
        "│Indicator│Value│",
        "├────┼────┼─────┤",
        "│A\u00b7\u00b7\u00b7│1\u00b7\u00b7\u00b7│2\u00b7\u00b7\u00b7\u00b7│",
        "│\u00b7\u00b7\u00b7\u00b7│3\u00b7\u00b7\u00b7│4\u00b7\u00b7\u00b7\u00b7│",
        "└────┴────┴─────┘",
    ]
    assert root.xpath("//fb:poem/fb:stanza/fb:v/fb:code/text()", namespaces=NS) == table_lines
    assert "After table." in "".join(root.xpath("./fb:body//text()", namespaces=NS))


def test_wide_table_wraps_cells_to_page_width() -> None:
    html = (
        "<html><head><title>Table</title></head><body><article><h1>Table</h1>"
        "<table>"
        "<tr><th>Показатель</th><th>Без автодополнения</th>"
        "<th>С автодополнением</th><th>Улучшение</th></tr>"
        "<tr><td>Количество синтаксических ошибок</td><td>~10 на 100 строк</td>"
        "<td>~3-5 на 100 строк</td><td>-50-70%</td></tr>"
        "<tr><td>Время на поиск документации</td><td>~15% рабочего времени</td>"
        "<td>~5% рабочего времени</td><td>-67%</td></tr>"
        "<tr><td>Очень длинное описание показателя</td>"
        "<td>Значение с большим количеством слов</td>"
        "<td>Ещё одно длинное значение</td><td>Результат</td></tr>"
        "</table></article></body></html>"
    )
    article = extract_article(html, "https://example.com/table")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    lines = fb2_poem_lines(root)
    assert lines
    assert max(len(line) for line in lines) <= TABLE_MAX_WIDTH
    assert lines[0].startswith("┌") and lines[0].endswith("┐")
    assert lines[-1].startswith("└") and lines[-1].endswith("┘")
    assert any(line.startswith("├") and line.endswith("┤") for line in lines)
    assert all(" | " not in line and "-+-" not in line for line in lines)
    flattened = " ".join(
        " ".join(line.replace("\u00b7", " ").split()) for line in lines
    )
    for fragment in (
        "Показатель",
        "Без",
        "автодополнения",
        "автодополнением",
        "Улучшение",
        "Количество",
        "синтаксических",
        "ошибок",
        "~10",
        "~3-5",
        "-50-70%",
        "Время",
        "документации",
        "~15%",
        "~5%",
        "-67%",
        "Очень",
        "длинное",
        "описание",
        "показателя",
        "количеством",
        "Результат",
    ):
        assert fragment in flattened
    assert len(lines) > 6


def test_table_box_borders_with_empty_cells_single_column_and_header_only() -> None:
    html = (
        "<html><head><title>Tables</title></head><body><article><h1>Tables</h1>"
        "<table><tr><th>A</th><th></th></tr><tr><td></td><td>B</td></tr></table>"
        "<p>Between.</p>"
        "<table><tr><th>Only</th></tr></table>"
        "</article></body></html>"
    )
    article = extract_article(html, "https://example.com/tables")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    lines = fb2_poem_lines(parse_fb2(xml))
    assert lines == [
        "┌─┬─┐",
        "│A│\u00b7│",
        "├─┼─┤",
        "│\u00b7│B│",
        "└─┴─┘",
        "┌────┐",
        "│Only│",
        "├────┤",
        "└────┘",
    ]


def test_table_renders_lines_in_one_poem_stanza_without_gaps() -> None:
    html = (
        "<html><head><title>Table</title></head><body><article><h1>Table</h1>"
        "<table>"
        "<tr><th>Step</th><th>Time</th></tr>"
        "<tr><td>Build</td><td>5 min</td></tr>"
        "<tr><td>Test</td><td>2 min</td></tr>"
        "</table></article></body></html>"
    )
    article = extract_article(html, "https://example.com/table")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    poems = root.xpath("//fb:poem", namespaces=NS)
    assert len(poems) == 1
    stanzas = poems[0].findall("fb:stanza", namespaces=NS)
    assert len(stanzas) == 1
    assert root.xpath("//fb:poem//fb:empty-line", namespaces=NS) == []
    assert root.xpath("//fb:p/fb:code", namespaces=NS) == []
    verses = stanzas[0].findall("fb:v", namespaces=NS)
    assert len(verses) == 6
    assert [etree.QName(verse[0]).localname for verse in verses] == ["code"] * 6
    rows = [verse.findtext("fb:code", namespaces=NS) for verse in verses]
    assert rows == [
        "┌─────┬─────┐",
        "│Step\u00b7│Time\u00b7│",
        "├─────┼─────┤",
        "│Build│5 min│",
        "│Test\u00b7│2 min│",
        "└─────┴─────┘",
    ]


def test_code_block_renders_lines_preserving_whitespace_and_crlf() -> None:
    source = "  ██░░  \r\n\r\nline 2\t\rthird"
    article = Article(
        title="Code",
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/code",
        annotation=None,
        blocks=[CodeBlock(source)],
    )
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    section = root.find("./fb:body/fb:section", NS)
    assert section is not None
    children = [child for child in section if isinstance(child.tag, str)]
    assert [etree.QName(child).localname for child in children] == ["poem"]
    assert root.xpath(".//fb:empty-line", namespaces=NS) == []
    poems = root.xpath(".//fb:poem", namespaces=NS)
    assert len(poems) == 1
    stanzas = poem_stanzas(poems[0])
    assert stanzas == [
        ["\u00b7\u00b7██░░  "],
        ["line 2\t", "third"],
    ]
    reconstructed = "\n\n".join(
        "\n".join(restore_leading_pad(line) for line in stanza)
        for stanza in stanzas
    )
    assert reconstructed == source.replace("\r\n", "\n").replace("\r", "\n")


def test_single_line_code_block_renders_as_one_poem_line() -> None:
    source = '    print("ok")'
    article = Article(
        title="Code",
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/code",
        annotation=None,
        blocks=[CodeBlock(source)],
    )
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    section = root.find("./fb:body/fb:section", NS)
    assert section is not None
    children = [child for child in section if isinstance(child.tag, str)]
    assert [etree.QName(child).localname for child in children] == ["poem"]
    poems = root.xpath(".//fb:poem", namespaces=NS)
    assert poem_stanzas(poems[0]) == [[
        "\u00b7\u00b7\u00b7\u00b7print(\"ok\")",
    ]]
    raw = poems[0].xpath(".//fb:v/fb:code/text()", namespaces=NS)
    assert raw == ["\u00b7\u00b7\u00b7\u00b7print(\"ok\")"]
    assert restore_leading_pad(raw[0]) == source


def test_code_block_blank_line_splits_poem_into_stanzas() -> None:
    source = "group one\nalso one\n\ngroup two\n\n\nlast"
    article = Article(
        title="Code",
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/code",
        annotation=None,
        blocks=[CodeBlock(source)],
    )
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    poems = root.xpath(".//fb:poem", namespaces=NS)
    assert len(poems) == 1
    assert root.xpath(".//fb:empty-line", namespaces=NS) == []
    stanzas = poem_stanzas(poems[0])
    assert stanzas == [
        ["group one", "also one"],
        ["group two"],
        ["last"],
    ]
    verse_texts = poems[0].xpath("./fb:stanza/fb:v/fb:code/text()", namespaces=NS)
    assert "" not in verse_texts
    reconstructed = "\n\n".join("\n".join(stanza) for stanza in stanzas)
    assert reconstructed == source.replace("\n\n\n", "\n\n")
    assert poems[0].xpath("./fb:stanza/fb:v/fb:code", namespaces=NS)


def test_code_block_leading_spaces_become_visible_pad_and_round_trip() -> None:
    source = (
        "Схема\n"
        "\n"
        "p=0.01   ████████░░░░░░░░  остаётся 60%\n"
        "         ░░░░░░░░████████  теряется 30%\n"
        "  шаг 1    шаг 2    шаг 3"
    )
    article = Article(
        title="Code",
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/code",
        annotation=None,
        blocks=[CodeBlock(source)],
    )
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    raw_lines = root.xpath(".//fb:poem/fb:stanza/fb:v/fb:code/text()", namespaces=NS)
    assert raw_lines == [
        "Схема",
        "p=0.01   ████████░░░░░░░░  остаётся 60%",
        "\u00b7" * 9 + "░░░░░░░░████████  теряется 30%",
        "\u00b7\u00b7шаг 1    шаг 2    шаг 3",
    ]
    reconstructed = "\n\n".join(
        "\n".join(restore_leading_pad(line) for line in stanza)
        for stanza in poem_stanzas(root.xpath(".//fb:poem", namespaces=NS)[0])
    )
    assert reconstructed == source


def test_harness_reliability_diagram_renders_as_embedded_image() -> None:
    source = load_fixture("harness_schema4_diagram.txt").rstrip("\n")
    article = Article(
        title="Code",
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/code",
        annotation=None,
        blocks=[CodeBlock(source)],
    )
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.xpath(".//fb:poem", namespaces=NS) == []
    assert source.splitlines()[0] not in "".join(
        root.xpath("./fb:body//text()", namespaces=NS)
    )
    images = root.xpath("./fb:body//fb:image", namespaces=NS)
    assert len(images) == 1
    assert images[0].get("alt") == "Схема 4. Как падает надёжность прогона"
    href = images[0].get(f"{{{XLINK_NS}}}href")
    assert href is not None and href.startswith("#img-")
    # The embedded image is the exact supplied diagram asset.
    asset = (
        Path(__file__).parents[1]
        / "src"
        / "html2fb2"
        / "assets"
        / "schema4-run-reliability.png"
    )
    assert asset.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    binaries = root.xpath(f"./fb:binary[@id=$id]", namespaces=NS, id=href[1:])
    assert len(binaries) == 1
    assert binaries[0].get("content-type") == "image/png"
    assert base64.b64decode(binaries[0].text or "") == asset.read_bytes()


def test_leading_blank_lines_and_empty_code_blocks_emit_nothing() -> None:
    article = Article(
        title="Code",
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/code",
        annotation=None,
        blocks=[
            CodeBlock("\n\n  first\n\nlast\n\n"),
            CodeBlock("\n\n"),
            CodeBlock(""),
            Paragraph([Text("After code.")]),
        ],
    )
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    poems = root.xpath(".//fb:poem", namespaces=NS)
    assert len(poems) == 1
    assert poem_stanzas(poems[0]) == [
        ["\u00b7\u00b7first"],
        ["last"],
    ]
    assert root.xpath(".//fb:empty-line", namespaces=NS) == []
    assert "After code." in "".join(root.xpath("./fb:body//text()", namespaces=NS))


def test_huge_table_spans_are_capped() -> None:
    html = (
        "<html><head><title>Table</title></head><body><article><h1>Table</h1>"
        "<table>"
        "<tr><td colspan='100000000' rowspan='100000000'>Huge</td></tr>"
        "<tr><td>Other</td></tr>"
        "</table>"
        "</article></body></html>"
    )
    article = extract_article(html, "https://example.com/table")
    table = next(block for block in article.blocks if isinstance(block, TableBlock))
    cell = table.rows[0].cells[0]
    assert cell.colspan == TABLE_MAX_SPAN
    assert cell.rowspan == TABLE_MAX_SPAN

    xml = render_fb2(article)
    validate_against_xsd(xml)
    lines = fb2_poem_lines(parse_fb2(xml))
    assert lines
    assert len(lines) <= TABLE_MAX_SPAN + 10


def test_nested_table_text_is_not_duplicated() -> None:
    html = (
        "<html><head><title>Table</title></head><body><article><h1>Table</h1>"
        "<table>"
        "<tr><td>Outer <table><tr><td>Inner cell</td></tr></table></td>"
        "<td>Right</td></tr>"
        "</table>"
        "</article></body></html>"
    )
    article = extract_article(html, "https://example.com/table")
    xml = render_fb2(article)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    body_text = "".join(root.xpath("./fb:body//text()", namespaces=NS))
    assert body_text.count("Inner cell") == 1
    assert "Outer" in body_text
    assert "Right" in body_text


def test_parse_date_text_reads_ru_months_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2 import settings
    from html2fb2.text import _parse_date_text

    assert _parse_date_text("5 января 2026") == date(2026, 1, 5)
    with monkeypatch.context() as m:
        m.setattr(
            settings,
            "RU_MONTHS",
            {**settings.RU_MONTHS, "тестября": 7},
        )
        assert _parse_date_text("15 тестября 2026") == date(2026, 7, 15)
    assert _parse_date_text("5 января 2026") == date(2026, 1, 5)
    with monkeypatch.context() as m:
        m.setattr(settings, "RU_MONTHS", {"марта": 3})
        assert _parse_date_text("15 марта 2026") == date(2026, 3, 15)
        assert _parse_date_text("5 января 2026") is None
    assert _parse_date_text("5 января 2026") == date(2026, 1, 5)
