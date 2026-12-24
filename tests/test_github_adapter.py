from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from lxml import etree

from html2fb2 import settings
from html2fb2.convert import (
    CrawlLimitError,
    FetchError,
    _parse_github_repo_url,
    convert_source,
    html_to_fb2,
)
from html2fb2.crawl import _github_doc_anchor_prefix
from html2fb2.settings import FB2_NS, XLINK_NS

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
XSD_PATH = ROOT / ".opencode" / "skills" / "fb-skill" / "references" / "fb21.xsd"
XLINK_XSD_PATH = XSD_PATH.with_name("xlink.xsd")
NS = {"fb": FB2_NS, "xlink": XLINK_NS}
REPO_URL = "https://github.com/justxor/Harness_ru"
RAW = "https://raw.githubusercontent.com/justxor/Harness_ru/main"


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def parse_fb2(xml: str) -> etree._Element:
    return etree.fromstring(xml.encode("utf-8"))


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


def normalize_text(text: str) -> str:
    return " ".join(text.split())


def restore_leading_pad(line: str) -> str:
    """Map a leading run of the visible filler U+00B7 back to spaces."""
    pad = len(line) - len(line.lstrip("\u00b7"))
    return " " * pad + line[pad:]


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def freezetime(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    return sleeps


def github_handler(records: list[str], docs: dict[str, bytes | str], **kwargs):
    defaults = {
        "README.md": load_fixture("github_readme.md").encode("utf-8"),
        "docs/guide.md": load_fixture("github_guide.md").encode("utf-8"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        prefix = f"https://raw.githubusercontent.com/justxor/Harness_ru/main/"
        if url.startswith(prefix):
            path = url[len(prefix) :]
            if path in docs:
                content = docs[path]
            elif path in defaults:
                content = defaults[path]
            else:
                return httpx.Response(404, text="not found", request=request)
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            ctype = "text/markdown; charset=utf-8"
            if path.endswith((".png", ".jpg", ".gif")):
                ctype = "image/png" if path.endswith(".png") else "image/jpeg"
            return httpx.Response(
                200,
                content=data,
                headers={"content-type": ctype},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    return handler


def test_parse_github_repo_url_only_accepts_repository_root() -> None:
    repo = _parse_github_repo_url(REPO_URL)
    assert repo is not None
    assert (repo.owner, repo.repo) == ("justxor", "Harness_ru")
    assert _parse_github_repo_url(REPO_URL + "/") is not None
    assert _parse_github_repo_url(REPO_URL + "/blob/main/README.md") is None
    assert _parse_github_repo_url("https://github.com/justxor") is None
    assert _parse_github_repo_url("https://gitlab.com/justxor/Harness_ru") is None


def test_github_readme_structures_links_and_mermaid() -> None:
    records: list[str] = []
    with make_client(github_handler(records, {})) as client:
        result = convert_source(REPO_URL, client=client)
    xml = result.xml
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.findtext(
        "./fb:description/fb:title-info/fb:book-title", namespaces=NS
    ) == "Harness Engineering"
    assert root.findtext(
        "./fb:description/fb:document-info/fb:src-url", namespaces=NS
    ) == REPO_URL
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    for expected in (
        "Вводный абзац с жирным",
        "Section Two",
        "Первый пункт",
        "Вложенный пункт A",
        "Первый шаг",
        "Цитата с выделением",
        "Сборка",
        "make build",
        "def deploy():",
        "graph TD",
        "A --> B",
        "якорем",
        "гайдом",
        "внешней ссылкой",
    ):
        assert expected in body_text
    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert "https://github.com/justxor/Harness_ru/blob/main/docs/guide.md" in hrefs
    assert "https://example.org/external" in hrefs
    assert "https://github.com/justxor/Harness_ru/blob/main/app.py" in hrefs
    assert not any("escape.md" in href for href in hrefs)
    section_ids = set(
        root.xpath(".//fb:body//fb:section/@id", namespaces=NS)
    )
    internal_hrefs = [href for href in hrefs if href.startswith("#")]
    anchor_prefix = _github_doc_anchor_prefix("README.md")
    assert f"#{anchor_prefix}section-two" in internal_hrefs
    assert all(href[1:] in section_ids for href in internal_hrefs)
    assert "За пределы" in body_text
    # Mermaid is preserved as a code block, never executed.
    code_blocks = [
        restore_leading_pad(line)
        for line in root.xpath(".//fb:poem//fb:code/text()", namespaces=NS)
    ]
    assert all("\n" not in block for block in code_blocks)
    assert "graph TD" in code_blocks
    assert "  A --> B" in code_blocks
    assert "def deploy():" in code_blocks
    assert '    return "ok"' in code_blocks
    # Without --images no image nodes, no binaries, and no media requests.
    assert root.xpath(".//fb:binary", namespaces=NS) == []
    assert root.xpath(".//fb:image", namespaces=NS) == []
    assert records == [f"{RAW}/README.md"]
    assert any("за пределы репозитория" in warning for warning in result.warnings)


def test_github_readme_diagram_codeblock_renders_line_by_line() -> None:
    expected_stanzas = [
        ["Схема 4. Как падает надёжность прогона"],
        [
            "p=0.01   ████████░░░░░░░░  остаётся 60%",
            "p=0.05   ██████░░░░░░░░░░  остаётся 40%",
            "         ░░░░░░░░████████  теряется 30%",
            "  шаг 1    шаг 2    шаг 3",
        ],
    ]
    records: list[str] = []
    with make_client(github_handler(records, {})) as client:
        result = convert_source(REPO_URL, client=client)
    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    poems = root.xpath(".//fb:poem", namespaces=NS)
    diagram = next(
        poem
        for poem in poems
        if poem.xpath(
            "string(./fb:stanza[1]/fb:v[1]/fb:code)", namespaces=NS
        )
        == expected_stanzas[0][0]
    )
    raw_stanzas = [
        [code.text or "" for code in stanza.xpath("./fb:v/fb:code", namespaces=NS)]
        for stanza in diagram.findall("fb:stanza", namespaces=NS)
    ]
    assert len(raw_stanzas) == 2
    assert raw_stanzas[0] == expected_stanzas[0]
    reconstructed = [
        [restore_leading_pad(line) for line in stanza]
        for stanza in raw_stanzas
    ]
    assert reconstructed == expected_stanzas
    assert raw_stanzas[1][2].startswith("\u00b7" * 9 + "░░░░░░░░")
    assert raw_stanzas[1][3].startswith("\u00b7\u00b7шаг 1")
    assert diagram.xpath(".//fb:empty-line", namespaces=NS) == []
    assert all(line for stanza in raw_stanzas for line in stanza)
    assert all("\n" not in line for stanza in raw_stanzas for line in stanza)
    assert records == [f"{RAW}/README.md"]


def test_github_readme_toc_anchors_resolve_to_unique_sections() -> None:
    records: list[str] = []
    with make_client(github_handler(records, {})) as client:
        result = convert_source(REPO_URL, client=client)
    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    for expected in (
        "Проверка ссылок: кириллица и пробелы",
        "40 приёмов",
        "Повторяющийся заголовок",
        "Это не Harness.io",
        "Глубокий заголовок",
        "неизвестный",
        "пустой",
    ):
        assert expected.casefold() in body_text.casefold()

    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    internal_targets = [
        href[1:] for href in hrefs if href.startswith("#")
    ]
    anchor_prefix = _github_doc_anchor_prefix("README.md")
    expected_targets = {
        f"{anchor_prefix}section-two",
        f"{anchor_prefix}проверка-ссылок-кириллица-и-пробелы",
        f"{anchor_prefix}40-приёмов",
        f"{anchor_prefix}повторяющийся-заголовок",
        f"{anchor_prefix}повторяющийся-заголовок-1",
        f"{anchor_prefix}это-не-harnessio",
        f"{anchor_prefix}глубокий-заголовок",
    }
    assert set(internal_targets) == expected_targets

    sections = body.xpath(".//fb:section[@id]", namespaces=NS)
    ids = [section.get("id") for section in sections]
    assert len(ids) == len(set(ids))
    for target in set(internal_targets):
        assert ids.count(target) == 1

    h2_section = body.xpath(
        f".//fb:section[@id='{anchor_prefix}section-two']",
        namespaces=NS,
    )
    assert len(h2_section) == 1
    h3_section = h2_section[0].xpath(
        f"./fb:section[@id='{anchor_prefix}это-не-harnessio']",
        namespaces=NS,
    )
    assert len(h3_section) == 1
    assert normalize_text(
        "".join(h3_section[0].xpath("./fb:title//text()", namespaces=NS))
    ) == "Это не Harness.io"
    assert not h3_section[0].xpath(".//fb:subtitle", namespaces=NS)
    h4_section = h3_section[0].xpath(
        f"./fb:section[@id='{anchor_prefix}глубокий-заголовок']",
        namespaces=NS,
    )
    assert len(h4_section) == 1
    assert not h4_section[0].xpath(".//fb:subtitle", namespaces=NS)

    # Unknown and malformed fragments stay plain text and never become links.
    assert not any("нет-такого" in href for href in hrefs)
    assert "#" not in hrefs
    # External links are not turned into internal anchors.
    assert "https://example.org/external" in hrefs
    assert (
        "https://github.com/justxor/Harness_ru/blob/main/docs/guide.md"
        in hrefs
    )


def test_github_readme_adjacent_headings_keep_only_anchored_empty_section() -> None:
    readme = (
        "# Adjacent headings\n\n"
        "## Dropped empty\n\n"
        "## Kept body\n\n"
        "Текст с [целью](#target-empty).\n\n"
        "## Target empty\n\n"
        "## After target\n\n"
        "Текст после цели.\n"
    )
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{RAW}/README.md":
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client)
    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    assert "Dropped empty" not in body_text
    assert "Kept body" in body_text
    assert "After target" in body_text
    assert "Текст с целью." in body_text
    assert "Текст после цели." in body_text
    anchor_prefix = _github_doc_anchor_prefix("README.md")
    target_id = f"{anchor_prefix}target-empty"
    target = body.xpath(
        f".//fb:section[@id='{target_id}']", namespaces=NS
    )
    assert len(target) == 1
    assert normalize_text(
        "".join(target[0].xpath("./fb:title//text()", namespaces=NS))
    ) == "Target empty"
    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert hrefs == [f"#{target_id}"]
    section_ids = root.xpath(".//fb:body//fb:section/@id", namespaces=NS)
    assert section_ids == [target_id]
    assert records == [f"{RAW}/README.md"]


def test_github_readme_empty_heading_does_not_create_dangling_anchor() -> None:
    readme = (
        "# Empty heading\n\n"
        "[пустой якорь](#section)\n\n"
        "## ![](docs/empty.png)\n\n"
        "[реальная ссылка](#real)\n\n"
        "## Real\n\n"
        "Текст.\n"
    )
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{RAW}/README.md":
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client)
    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    assert "пустой якорь" in body_text
    assert "реальная ссылка" in body_text
    assert "Real" in body_text
    anchor_prefix = _github_doc_anchor_prefix("README.md")
    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert hrefs == [f"#{anchor_prefix}real"]
    section_ids = root.xpath(".//fb:body//fb:section/@id", namespaces=NS)
    assert section_ids == [f"{anchor_prefix}real"]
    assert records == [f"{RAW}/README.md"]


def test_github_readme_crawl_namespaces_anchors_per_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    readme = (
        "# README\n\n"
        "[Общий раздел](#общий-раздел)\n\n"
        "[Гайд](docs/guide.md)\n\n"
        "## Общий раздел\n\n"
        "Текст README.\n"
    )
    guide = (
        "# Guide\n\n"
        "[Общий раздел](#общий-раздел)\n\n"
        "## Общий раздел\n\n"
        "Текст guide.\n"
    )
    docs = {"README.md": readme, "docs/guide.md": guide}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        prefix = f"{RAW}/"
        if url.startswith(prefix):
            path = url[len(prefix) :]
            text = docs.get(path)
            if text is not None:
                return httpx.Response(
                    200,
                    text=text,
                    headers={"content-type": "text/markdown; charset=utf-8"},
                    request=request,
                )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client, crawl=True)
    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    assert records == [f"{RAW}/README.md", f"{RAW}/docs/guide.md"]
    chapters = body.xpath("./fb:section", namespaces=NS)
    assert len(chapters) == 2
    readme_chapter, guide_chapter = chapters
    all_ids = body.xpath(".//fb:section/@id", namespaces=NS)
    assert len(all_ids) == len(set(all_ids))

    readme_hrefs = [
        href
        for href in readme_chapter.xpath(
            ".//fb:a/@xlink:href", namespaces=NS
        )
        if href.startswith("#")
    ]
    guide_hrefs = [
        href
        for href in guide_chapter.xpath(
            ".//fb:a/@xlink:href", namespaces=NS
        )
        if href.startswith("#")
    ]
    assert len(readme_hrefs) == 1
    assert len(guide_hrefs) == 1
    readme_target = readme_hrefs[0][1:]
    guide_target = guide_hrefs[0][1:]
    assert readme_target.startswith(
        _github_doc_anchor_prefix("README.md")
    )
    assert guide_target.startswith(
        _github_doc_anchor_prefix("docs/guide.md")
    )
    assert readme_target != guide_target
    assert readme_target in all_ids
    assert guide_target in all_ids
    assert readme_chapter.xpath(
        f".//fb:section[@id='{readme_target}']", namespaces=NS
    )
    assert not guide_chapter.xpath(
        f".//fb:section[@id='{readme_target}']", namespaces=NS
    )
    assert guide_chapter.xpath(
        f".//fb:section[@id='{guide_target}']", namespaces=NS
    )
    assert not readme_chapter.xpath(
        f".//fb:section[@id='{guide_target}']", namespaces=NS
    )


def test_github_readme_crawl_bfs_documents_and_skips_code_external(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    sleeps = freezetime(monkeypatch)
    docs = {"docs/deep/part.md": load_fixture("github_deep.md")}
    with make_client(github_handler(records, docs)) as client:
        result = convert_source(REPO_URL, client=client, crawl=True)
    assert sleeps == [1.0, 1.0]
    xml = result.xml
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.findtext(
        "./fb:description/fb:title-info/fb:book-title", namespaces=NS
    ) == "Harness Engineering"
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles == ["Harness Engineering", "Руководство", "Глубокий документ"]
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Текст руководства" in body_text
    assert "Третий уровень" in body_text
    assert records == [
        f"{RAW}/README.md",
        f"{RAW}/docs/guide.md",
        f"{RAW}/docs/deep/part.md",
    ]
    assert not any("app.py" in url for url in records)
    assert not any("example.org" in url for url in records)
    assert not any("escape.md" in url for url in records)


def test_github_crawl_unavailable_linked_document_becomes_note_with_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{RAW}/README.md":
            readme = load_fixture("github_readme.md").replace(
                "docs/guide.md", "docs/missing.md"
            )
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client, crawl=True)
    xml = result.xml
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles[0] == "Harness Engineering"
    assert titles[1] == "missing.md"
    unavailable = sections[1]
    text = normalize_text("".join(unavailable.itertext()))
    assert "Материал недоступен" in text
    hrefs = unavailable.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://github.com/justxor/Harness_ru/blob/main/docs/missing.md" in hrefs
    assert any("Недоступен документ" in warning for warning in result.warnings)
    assert f"{RAW}/docs/missing.md" in records


def test_github_readme_falls_back_to_master_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md":
            return httpx.Response(
                200,
                text="# Master README\n\nТекст из ветки master.\n",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client)
    validate_against_xsd(result.xml)
    assert "Текст из ветки master." in result.xml
    assert "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md" in records
    assert records == [
        "https://raw.githubusercontent.com/justxor/Harness_ru/main/README.md",
        "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
    ]


def test_github_readme_fast_path_main_does_not_call_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    handler = github_handler(records, {})

    def guarded_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://api.github.com/"):
            records.append(url)
            return httpx.Response(500, text="api should not be called", request=request)
        return handler(request)

    with make_client(guarded_handler) as client:
        result = convert_source(REPO_URL, client=client)
    validate_against_xsd(result.xml)
    assert records == [f"{RAW}/README.md"]


def test_github_readme_api_fallback_uses_ref_for_crawl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"
    trunk_raw = "https://raw.githubusercontent.com/justxor/Harness_ru/trunk"
    readme = (
        "# Harness Engineering\n\n"
        "Текст из нестандартного README.\n\n"
        "[Руководство](docs/guide.md)\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url in (
            f"{RAW}/README.md",
            "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        ):
            return httpx.Response(404, text="not found", request=request)
        if url == api_url:
            assert request.headers.get("accept") == "application/vnd.github+json"
            return httpx.Response(
                200,
                json={
                    "name": "README.ru.md",
                    "path": "README.ru.md",
                    "download_url": f"{trunk_raw}/README.ru.md",
                },
                headers={"content-type": "application/json; charset=utf-8"},
                request=request,
            )
        if url == f"{trunk_raw}/README.ru.md":
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        if url == f"{trunk_raw}/docs/guide.md":
            return httpx.Response(
                200,
                text="# Руководство\n\nТекст руководства на trunk.\n",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client, crawl=True)

    validate_against_xsd(result.xml)
    assert "Текст из нестандартного README." in result.xml
    assert "Текст руководства на trunk." in result.xml
    assert records == [
        f"{RAW}/README.md",
        "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        api_url,
        f"{trunk_raw}/README.ru.md",
        f"{trunk_raw}/docs/guide.md",
    ]
    root = parse_fb2(result.xml)
    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert "https://github.com/justxor/Harness_ru/blob/trunk/docs/guide.md" in hrefs


@pytest.mark.parametrize(
    "download_url",
    [
        "https://raw.githubusercontent.com/other/Harness_ru/main/README.md",
        "https://raw.githubusercontent.com/justxor/other/main/README.md",
        "https://evil.example.com/justxor/Harness_ru/main/README.md",
        "https://raw.githubusercontent.com/justxor/Harness_ru/main",
    ],
)
def test_github_readme_api_rejects_invalid_download_url(
    monkeypatch: pytest.MonkeyPatch, download_url: str
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url in (
            f"{RAW}/README.md",
            "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        ):
            return httpx.Response(404, text="not found", request=request)
        if url == api_url:
            return httpx.Response(
                200,
                json={"download_url": download_url},
                headers={"content-type": "application/json; charset=utf-8"},
                request=request,
            )
        if url == download_url:
            return httpx.Response(
                200,
                text="# Чужой README\n\nSECRET FOREIGN README",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="download_url"):
            convert_source(REPO_URL, client=client)

    assert records == [
        f"{RAW}/README.md",
        "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        api_url,
    ]
    assert download_url not in records


def test_github_readme_api_404_reports_missing_readme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(str(request.url))
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="Не удалось найти README"):
            convert_source(REPO_URL, client=client)

    assert records == [
        f"{RAW}/README.md",
        "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        api_url,
    ]


def test_github_readme_api_metadata_limit_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"
    oversized = b"{" + b" " * settings.GITHUB_API_MAX_METADATA_BYTES + b"}"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == api_url:
            return httpx.Response(
                200,
                content=oversized,
                headers={"content-type": "application/json; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="лимит"):
            convert_source(REPO_URL, client=client)

    assert records[-1] == api_url
    assert len(records) == 3


def test_github_readme_api_invalid_json_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == api_url:
            return httpx.Response(
                200,
                text="<html>not json</html>",
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="некорректный JSON"):
            convert_source(REPO_URL, client=client)

    assert records[-1] == api_url


@pytest.mark.parametrize("ref_field", ["url", "_links.self"])
def test_github_readme_api_uses_metadata_ref_and_path_for_slash_branch(
    monkeypatch: pytest.MonkeyPatch, ref_field: str
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"
    repo_raw = "https://raw.githubusercontent.com/justxor/Harness_ru"
    branch_raw = f"{repo_raw}/feature/x"
    self_url = (
        "https://api.github.com/repos/justxor/Harness_ru/contents/README.md"
        "?ref=feature%2Fx"
    )
    metadata: dict[str, object] = {
        "path": "README.md",
        "download_url": f"{branch_raw}/README.md",
        "url": self_url,
        "_links": {"self": self_url},
    }
    if ref_field == "_links.self":
        metadata.pop("url")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url in (f"{RAW}/README.md", f"{repo_raw}/master/README.md"):
            return httpx.Response(404, text="not found", request=request)
        if url == api_url:
            return httpx.Response(
                200,
                json=metadata,
                headers={"content-type": "application/json; charset=utf-8"},
                request=request,
            )
        if url == f"{branch_raw}/README.md":
            return httpx.Response(
                200,
                text=(
                    "# Harness Engineering\n\n"
                    "Текст README на ветке с слэшем.\n\n"
                    "[Руководство](docs/guide.md)\n"
                ),
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        if url == f"{branch_raw}/docs/guide.md":
            return httpx.Response(
                200,
                text="# Руководство\n\nТекст гайда на ветке feature/x.\n",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client, crawl=True)

    validate_against_xsd(result.xml)
    assert "Текст README на ветке с слэшем." in result.xml
    assert "Текст гайда на ветке feature/x." in result.xml
    assert records == [
        f"{RAW}/README.md",
        f"{repo_raw}/master/README.md",
        api_url,
        f"{branch_raw}/README.md",
        f"{branch_raw}/docs/guide.md",
    ]
    root = parse_fb2(result.xml)
    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    assert (
        "https://github.com/justxor/Harness_ru/blob/feature/x/docs/guide.md"
        in hrefs
    )


def test_github_readme_api_cross_host_redirect_keeps_graceful_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[str] = []
    freezetime(monkeypatch)
    api_url = "https://api.github.com/repos/justxor/Harness_ru/readme"
    evil_url = "https://evil.example.com/readme"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url in (
            f"{RAW}/README.md",
            "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        ):
            return httpx.Response(404, text="not found", request=request)
        if url == api_url:
            return httpx.Response(
                302, headers={"location": evil_url}, request=request
            )
        if url == evil_url:
            return httpx.Response(
                200,
                text="# Чужой API\n\nSECRET EVIL API",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client)

    validate_against_xsd(result.xml)
    assert records == [
        f"{RAW}/README.md",
        "https://raw.githubusercontent.com/justxor/Harness_ru/master/README.md",
        api_url,
    ]
    assert evil_url not in records
    assert "SECRET EVIL API" not in result.xml
    assert "Чужой API" not in result.xml
    assert "Материал недоступен" in result.xml
    assert any(
        "Недоступен документ" in warning and "неразрешённый" in warning
        for warning in result.warnings
    )


def test_github_crawl_enforces_document_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    links = "\n".join(f"- [Док {i}](doc{i}.md)" for i in range(30))
    readme = f"# Большой README\n\n{links}\n"
    freezetime(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{RAW}/README.md":
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(
            200,
            text="# Документ\n\nТекст.\n",
            headers={"content-type": "text/markdown; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(CrawlLimitError, match="лимит документов"):
            convert_source(REPO_URL, client=client, crawl=True)


def test_github_images_flags_do_not_fetch_media_without_opt_in() -> None:
    records: list[str] = []
    with make_client(github_handler(records, {})) as client:
        xml = html_to_fb2(REPO_URL, client=client)
    assert records == [f"{RAW}/README.md"]
    assert "<binary" not in xml


def test_github_raw_cross_host_redirect_linked_document_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    evil_url = "https://evil.example.com/readme.md"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{RAW}/README.md":
            return httpx.Response(
                200,
                text=load_fixture("github_readme.md"),
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        if url == f"{RAW}/docs/guide.md":
            return httpx.Response(
                302, headers={"location": evil_url}, request=request
            )
        if url == evil_url:
            return httpx.Response(
                200,
                text="# Чужой документ\n\nSECRET EVIL GITHUB",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client, crawl=True)

    validate_against_xsd(result.xml)
    assert records == [f"{RAW}/README.md", f"{RAW}/docs/guide.md"]
    assert evil_url not in records
    assert "SECRET EVIL GITHUB" not in result.xml
    assert "Чужой документ" not in result.xml
    assert any(
        "Недоступен документ" in warning and "неразрешённый" in warning
        for warning in result.warnings
    )
    root = parse_fb2(result.xml)
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles[0] == "Harness Engineering"
    assert titles[1] == "guide.md"


def test_github_raw_cross_host_redirect_root_readme_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    evil_url = "https://evil.example.com/readme.md"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{RAW}/README.md":
            return httpx.Response(
                302, headers={"location": evil_url}, request=request
            )
        if url == evil_url:
            return httpx.Response(
                200,
                text="# Чужой README\n\nSECRET EVIL ROOT",
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client)

    validate_against_xsd(result.xml)
    assert records == [f"{RAW}/README.md"]
    assert evil_url not in records
    assert "SECRET EVIL ROOT" not in result.xml
    assert "Чужой README" not in result.xml
    assert "Материал недоступен" in result.xml
    assert any(
        "Недоступен документ" in warning and "неразрешённый" in warning
        for warning in result.warnings
    )


def test_github_readme_heading_anchors_preserve_underscores_and_skip_image_alt() -> None:
    readme = (
        "# README\n\n"
        "[Первый](#foo_bar)\n\n"
        "[Повтор](#foo_bar-1)\n\n"
        "[Код](#bar_baz)\n\n"
        "[Установка](#установка)\n\n"
        "## foo_bar\n\n"
        "Текст первого раздела.\n\n"
        "## foo_bar\n\n"
        "Текст повторного раздела.\n\n"
        "## `bar_baz`\n\n"
        "Текст раздела с кодом.\n\n"
        "## ![logo](logo.png) Установка\n\n"
        "Текст установки.\n"
    )
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{RAW}/README.md":
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(REPO_URL, client=client)

    validate_against_xsd(result.xml)
    assert _review_reference_errors(result.xml) == []
    root = parse_fb2(result.xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    anchor_prefix = _github_doc_anchor_prefix("README.md")
    expected_titles = [
        (f"{anchor_prefix}foo_bar", "foo_bar"),
        (f"{anchor_prefix}foo_bar-1", "foo_bar"),
        (f"{anchor_prefix}bar_baz", "bar_baz"),
        (f"{anchor_prefix}установка", "Установка"),
    ]
    expected_ids = [anchor_id for anchor_id, _title in expected_titles]
    hrefs = root.xpath(".//fb:body//fb:a/@xlink:href", namespaces=NS)
    internal_hrefs = [href for href in hrefs if href.startswith("#")]
    assert internal_hrefs == [f"#{anchor_id}" for anchor_id in expected_ids]
    section_ids = body.xpath(".//fb:section/@id", namespaces=NS)
    assert len(section_ids) == len(set(section_ids))
    for anchor_id, expected_title in expected_titles:
        assert section_ids.count(anchor_id) == 1
        sections = body.xpath(
            f".//fb:section[@id='{anchor_id}']", namespaces=NS
        )
        assert len(sections) == 1
        title_text = normalize_text(
            "".join(sections[0].xpath("./fb:title//text()", namespaces=NS))
        )
        assert title_text == expected_title
    body_text = normalize_text("".join(body.itertext()))
    assert "Текст раздела с кодом." in body_text
    assert "Текст установки." in body_text
    assert records == [f"{RAW}/README.md"]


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
        "validate_fb2_github_review_0022", script
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tree = etree.ElementTree(parse_fb2(xml))
    return module.check_references(tree)
