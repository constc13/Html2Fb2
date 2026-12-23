from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from lxml import etree

from html2fb2.convert import (
    FB2_NS,
    XLINK_NS,
    CrawlLimitError,
    _parse_github_repo_url,
    convert_source,
    html_to_fb2,
)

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
    assert not any(href.startswith("#") for href in hrefs)
    assert "За пределы" in body_text
    # Mermaid is preserved as a code block, never executed.
    code_blocks = root.xpath(".//fb:p/fb:code/text()", namespaces=NS)
    assert any("graph TD" in block and "A --> B" in block for block in code_blocks)
    # Without --images no image nodes, no binaries, and no media requests.
    assert root.xpath(".//fb:binary", namespaces=NS) == []
    assert root.xpath(".//fb:image", namespaces=NS) == []
    assert records == [f"{RAW}/README.md"]
    assert any("за пределы репозитория" in warning for warning in result.warnings)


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
    evil_url = "https://evil.example.com/readme.md"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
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
    evil_url = "https://evil.example.com/readme.md"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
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
    assert "SECRET EVIL ROOT" not in result.xml
    assert "Чужой README" not in result.xml
    assert "Материал недоступен" in result.xml
    assert any(
        "Недоступен документ" in warning and "неразрешённый" in warning
        for warning in result.warnings
    )
