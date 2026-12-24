from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from lxml import etree

from html2fb2 import settings
from html2fb2.cli import main
from html2fb2.convert import (
    CrawlLimitError,
    FetchError,
    convert_source,
    save_fb2,
)
from html2fb2.fetch import _CrawlSession
from html2fb2.settings import FB2_NS, XLINK_NS

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
XSD_PATH = ROOT / ".opencode" / "skills" / "fb-skill" / "references" / "fb21.xsd"
XLINK_XSD_PATH = XSD_PATH.with_name("xlink.xsd")
NS = {"fb": FB2_NS, "xlink": XLINK_NS}
SEED_ID = "1076594"
SEED_URL = f"https://habr.com/ru/companies/macloud/articles/{SEED_ID}/"
SEED_TITLE = "Старт обхода Habr"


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


def make_habr_page(
    article_id: str,
    title: str,
    body: str,
    *,
    blog: str = "macloud",
    published: str = "2026-01-10",
) -> str:
    canonical = f"https://habr.com/ru/companies/{blog}/articles/{article_id}/"
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>{title} / Хабр</title>
  <link rel="canonical" href="{canonical}">
  <meta property="og:title" content="{title}">
  <meta property="og:url" content="{canonical}">
  <meta property="og:description" content="Описание {title}.">
</head>
<body>
<main><article>
  <span class="tm-user-info__username">Author {article_id}</span>
  <time datetime="{published}T10:00:00.000Z">{published}</time>
  <h1 class="tm-title tm-title_h1"><span>{title}</span></h1>
  <div class="article-formatted-body article-formatted-body_version-1"><div>
    {body}
  </div></div>
</article></main>
</body>
</html>
"""


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def freezetime(monkeypatch: pytest.MonkeyPatch) -> tuple[list[float], list[float]]:
    clock = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    return sleeps, clock


def test_habr_crawl_bfs_hierarchy_depth_cycle_and_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    pages = {
        "1076595": make_habr_page(
            "1076595",
            "Статья A",
            "<p>Текст A. <a href=\"https://habr.com/ru/companies/macloud/articles/1076594/\">Старт</a> "
            "<a href=\"https://habr.com/ru/companies/macloud/articles/1076595/\">Себя</a> "
            "<a href=\"https://habr.com/ru/companies/macloud/articles/1076597/\">C</a> "
            "<a href=\"https://habr.com/ru/companies/other/articles/999999/\">Чужой</a></p>",
        ),
        "1076596": make_habr_page(
            "1076596",
            "Статья B",
            "<p>Текст B. <a href=\"https://habr.com/ru/companies/macloud/articles/1076595/\">A</a> "
            "<a href=\"https://habr.com/ru/companies/macloud/articles/1076597/\">C</a> "
            "<a href=\"https://habr.com/ru/companies/macloud/articles/1076598/\">D</a></p>",
        ),
        "1076597": make_habr_page(
            "1076597",
            "Статья C",
            "<p>Текст C. <a href=\"https://habr.com/ru/companies/macloud/articles/1076599/\">E</a></p>",
        ),
        "1076598": make_habr_page("1076598", "Статья D", "<p>Текст D.</p>"),
        "1076599": make_habr_page("1076599", "Статья E", "<p>Текст E.</p>"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        match = re.match(
            r"^/ru/companies/([^/]+)/articles/(\d+)/$", urlsplit(url).path
        )
        if match is None or match.group(1) != "macloud":
            return httpx.Response(404, text="not found", request=request)
        article_id = match.group(2)
        if article_id == SEED_ID:
            text = load_fixture("habr_crawl_seed.html")
        elif article_id in pages:
            text = pages[article_id]
        else:
            return httpx.Response(404, text="not found", request=request)
        return httpx.Response(
            200,
            text=text,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        result = convert_source(SEED_URL, client=client, crawl=True)

    xml = result.xml
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.findtext("./fb:description/fb:title-info/fb:book-title", namespaces=NS) == SEED_TITLE
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles == [
        SEED_TITLE,
        "Статья A",
        "Статья B",
        "Статья C",
        "Статья D",
    ]
    canonical = [
        f"https://habr.com/ru/companies/macloud/articles/{article_id}/"
        for article_id in ("1076594", "1076595", "1076596", "1076597", "1076598")
    ]
    assert records == canonical
    assert len(records) == len(set(records))
    assert not any("999999" in url for url in records)
    assert not any("1076599" in url for url in records)
    assert not any("example.org" in url for url in records)
    assert not any("/users/" in url for url in records)


def test_habr_crawl_unavailable_page_keeps_note_and_other_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        path = urlsplit(url).path
        if path.endswith(f"/articles/{SEED_ID}/"):
            return httpx.Response(
                200,
                text=load_fixture("habr_crawl_seed.html"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if path.endswith("/articles/1076595/"):
            return httpx.Response(
                200,
                text=make_habr_page("1076595", "Статья A", "<p>Текст A.</p>"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if path.endswith("/articles/1076596/"):
            return httpx.Response(500, text="server error", request=request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(SEED_URL, client=client, crawl=True)

    xml = result.xml
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles == [SEED_TITLE, "Статья A", "Недоступный материал"]
    unavailable = sections[2]
    text = normalize_text("".join(unavailable.itertext()))
    assert "Материал недоступен" in text
    hrefs = unavailable.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert "https://habr.com/ru/companies/macloud/articles/1076596/" in hrefs
    assert "Текст A." in normalize_text("".join(sections[1].itertext()))
    assert any(
        "Недоступна страница" in warning and "1076596" in warning
        for warning in result.warnings
    )
    assert "https://habr.com/ru/companies/macloud/articles/1076596/" in records


def test_habr_crawl_document_limit_raises_without_partial_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    freezetime(monkeypatch)
    links = "\n".join(
        f'<a href="https://habr.com/ru/companies/macloud/articles/{800000 + index}/">'
        f"Док {index}</a>"
        for index in range(30)
    )
    seed_page = make_habr_page(SEED_ID, SEED_TITLE, f"<p>Текст старта. {links}</p>")

    def handler(request: httpx.Request) -> httpx.Response:
        path = urlsplit(str(request.url)).path
        if path.endswith(f"/articles/{SEED_ID}/"):
            text = seed_page
        else:
            match = re.search(r"/articles/(\d+)/$", path)
            article_id = match.group(1) if match else "unknown"
            text = make_habr_page(article_id, f"Статья {article_id}", "<p>Текст.</p>")
        return httpx.Response(
            200,
            text=text,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    output = tmp_path / "Out" / "crawl.fb2"
    with make_client(handler) as client:
        with pytest.raises(CrawlLimitError, match="лимит документов"):
            save_fb2(SEED_URL, output=output, client=client, crawl=True)
    assert not output.exists()
    assert not output.parent.exists()


def test_habr_crawl_sequential_requests_and_domain_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps, clock = freezetime(monkeypatch)
    timestamps: list[float] = []
    active = [0]
    max_active = [0]
    seed_page = make_habr_page(
        SEED_ID,
        SEED_TITLE,
        '<p>Старт. <a href="https://habr.com/ru/companies/macloud/articles/1076595/">A</a> '
        '<a href="https://habr.com/ru/companies/macloud/articles/1076596/">B</a></p>',
    )

    def handler(request: httpx.Request) -> httpx.Response:
        timestamps.append(clock[0])
        active[0] += 1
        max_active[0] = max(max_active[0], active[0])
        try:
            path = urlsplit(str(request.url)).path
            match = re.search(r"/articles/(\d+)/$", path)
            article_id = match.group(1) if match else ""
            if article_id == SEED_ID:
                text = seed_page
            else:
                text = make_habr_page(article_id, f"Статья {article_id}", "<p>Текст.</p>")
            return httpx.Response(
                200,
                text=text,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        finally:
            active[0] -= 1

    with make_client(handler) as client:
        convert_source(SEED_URL, client=client, crawl=True)

    assert len(timestamps) == 3
    assert timestamps == [0.0, 1.0, 2.0]
    assert sleeps == [1.0, 1.0]
    assert max_active == [1]


def test_habr_crawl_page_byte_limit_is_conversion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    monkeypatch.setattr("html2fb2.settings.CRAWL_MAX_PAGE_BYTES", 200)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=load_fixture("habr_crawl_seed.html"),
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(CrawlLimitError, match="лимит размера страницы"):
            convert_source(SEED_URL, client=client, crawl=True)


def test_habr_crawl_total_byte_limit_is_conversion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    seed_page = load_fixture("habr_crawl_seed.html")
    seed_bytes = len(seed_page.encode("utf-8"))
    monkeypatch.setattr("html2fb2.settings.CRAWL_MAX_PAGE_BYTES", 100000)
    monkeypatch.setattr("html2fb2.settings.CRAWL_MAX_TOTAL_BYTES", seed_bytes + 50)
    linked = make_habr_page("1076595", "Статья A", "<p>" + "Текст A. " * 30 + "</p>")

    def handler(request: httpx.Request) -> httpx.Response:
        path = urlsplit(str(request.url)).path
        if path.endswith(f"/articles/{SEED_ID}/"):
            return httpx.Response(
                200,
                text=seed_page,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(
            200,
            text=linked,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(CrawlLimitError, match="суммарный лимит"):
            convert_source(SEED_URL, client=client, crawl=True)


def test_habr_crawl_cross_host_redirect_becomes_unavailable_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    evil_url = "https://evil.example.com/stolen"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == SEED_URL:
            return httpx.Response(
                200,
                text=load_fixture("habr_crawl_seed.html"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://habr.com/ru/companies/macloud/articles/1076595/":
            return httpx.Response(
                302,
                headers={"location": evil_url},
                request=request,
            )
        if url == "https://habr.com/ru/companies/macloud/articles/1076596/":
            return httpx.Response(
                200,
                text=make_habr_page("1076596", "Статья B", "<p>Текст B.</p>"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == evil_url:
            return httpx.Response(
                200,
                text=make_habr_page(
                    "999999", "Чужая страница", "<p>SECRET EVIL CONTENT</p>"
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(SEED_URL, client=client, crawl=True)

    validate_against_xsd(result.xml)
    assert records == [
        SEED_URL,
        "https://habr.com/ru/companies/macloud/articles/1076595/",
        "https://habr.com/ru/companies/macloud/articles/1076596/",
    ]
    assert evil_url not in records
    assert "SECRET EVIL CONTENT" not in result.xml
    assert "Чужая страница" not in result.xml
    assert "Материал недоступен" in result.xml
    assert any(
        "Недоступна страница" in warning
        and "1076595" in warning
        and "неразрешённый" in warning
        for warning in result.warnings
    )
    root = parse_fb2(result.xml)
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles == [SEED_TITLE, "Недоступный материал", "Статья B"]


def test_habr_crawl_seed_cross_host_redirect_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    evil_url = "https://evil.example.com/seed"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == SEED_URL:
            return httpx.Response(302, headers={"location": evil_url}, request=request)
        if url == evil_url:
            return httpx.Response(
                200,
                text=make_habr_page("999999", "Чужой старт", "<p>SECRET EVIL SEED</p>"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(SEED_URL, client=client, crawl=True)

    validate_against_xsd(result.xml)
    assert records == [SEED_URL]
    assert evil_url not in records
    assert "SECRET EVIL SEED" not in result.xml
    assert "Чужой старт" not in result.xml
    assert "Материал недоступен" in result.xml
    assert any(
        "Недоступна страница" in warning and "неразрешённый" in warning
        for warning in result.warnings
    )


def test_habr_crawl_allowed_redirect_resolves_relative_links_from_final_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    start_url = "https://www.habr.com/ru/companies/macloud/articles/1076594/"
    final_url = "https://habr.com/ru/companies/macloud/articles/1076594/"
    linked_url = "https://habr.com/ru/companies/macloud/articles/1076595/"
    seed_page = make_habr_page(
        SEED_ID,
        SEED_TITLE,
        '<p>Старт. <a href="/ru/companies/macloud/articles/1076595/">A</a></p>',
    )
    seed_page = re.sub(r'\s*<link rel="canonical"[^>]*>', "", seed_page)
    seed_page = re.sub(r'\s*<meta property="og:url"[^>]*>', "", seed_page)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        assert request.method == "GET"
        if url == start_url:
            return httpx.Response(
                302,
                headers={"location": final_url},
                request=request,
            )
        if url == final_url:
            return httpx.Response(
                200,
                text=seed_page,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == linked_url:
            return httpx.Response(
                200,
                text=make_habr_page("1076595", "Статья A", "<p>Текст A.</p>"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(start_url, client=client, crawl=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in root.xpath("./fb:body/fb:section", namespaces=NS)
    ]
    assert titles == [SEED_TITLE, "Статья A"]
    assert records == [start_url, final_url, linked_url]
    assert root.findtext(
        "./fb:description/fb:document-info/fb:src-url", namespaces=NS
    ) == final_url


def test_fetch_text_rejects_redirect_chain_over_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        index = int(url.rsplit("/r", 1)[1])
        if index < 6:
            return httpx.Response(
                302,
                headers={"location": f"/r{index + 1}"},
                request=request,
            )
        return httpx.Response(200, text="ok", request=request)

    with make_client(handler) as client:
        session = _CrawlSession(client=client, timeout=5.0)
        with pytest.raises(FetchError, match="слишком много редиректов"):
            session.fetch_text(
                "https://habr.com/r0", allowed_hosts=settings.HABR_PAGE_HOSTS
            )
    assert records == [f"https://habr.com/r{index}" for index in range(6)]


@pytest.mark.parametrize("status", [302, 303])
def test_fetch_text_redirect_without_location_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(str(request.url))
        return httpx.Response(status, request=request)

    with make_client(handler) as client:
        session = _CrawlSession(client=client, timeout=5.0)
        with pytest.raises(FetchError, match="Location"):
            session.fetch_text(
                "https://habr.com/start", allowed_hosts=settings.HABR_PAGE_HOSTS
            )
    assert records == ["https://habr.com/start"]


def test_fetch_text_redirect_hops_observe_domain_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps, clock = freezetime(monkeypatch)
    timestamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        timestamps.append(clock[0])
        if url == "https://habr.com/one":
            return httpx.Response(
                302, headers={"location": "/two"}, request=request
            )
        return httpx.Response(
            200,
            text="ready",
            headers={"content-type": "text/plain; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        session = _CrawlSession(client=client, timeout=5.0)
        fetched = session.fetch_text(
            "https://habr.com/one", allowed_hosts=settings.HABR_PAGE_HOSTS
        )

    assert fetched == ("ready", "https://habr.com/two")
    assert timestamps == [0.0, 1.0]
    assert sleeps == [1.0]


def test_fetch_text_undecodable_body_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    broken_url = "https://habr.com/broken"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"\xff\xfeA",
            headers={"content-type": "text/html; charset=utf-16-le"},
            request=request,
        )

    with make_client(handler) as client:
        session = _CrawlSession(client=client, timeout=5.0)
        with pytest.raises(FetchError) as excinfo:
            session.fetch_text(
                broken_url, allowed_hosts=settings.HABR_PAGE_HOSTS
            )
    assert broken_url in str(excinfo.value)


def test_habr_crawl_undecodable_linked_page_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    child_url = "https://habr.com/ru/companies/macloud/articles/1076595/"
    seed_page = make_habr_page(
        SEED_ID,
        SEED_TITLE,
        f'<p>Текст. <a href="{child_url}">Дочерняя</a></p>',
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == SEED_URL:
            return httpx.Response(
                200,
                text=seed_page,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == child_url:
            return httpx.Response(
                200,
                content=b"\xff\xfeA",
                headers={"content-type": "text/html; charset=utf-16-le"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(SEED_URL, client=client, crawl=True)

    assert any(
        "Недоступна страница" in warning and "1076595" in warning
        for warning in result.warnings
    )
    root = parse_fb2(result.xml)
    sections = root.xpath("./fb:body/fb:section", namespaces=NS)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in sections
    ]
    assert titles[0] == SEED_TITLE
    assert titles[1] == "Недоступный материал"
    unavailable_text = normalize_text("".join(sections[1].itertext()))
    assert "Материал недоступен" in unavailable_text
    assert child_url in result.xml


def linkless_seed_page() -> str:
    return make_habr_page(
        SEED_ID,
        SEED_TITLE,
        "<p>Текст без исходящих ссылок. " + ("слово " * 400) + "</p>",
    )


def test_habr_crawl_seed_ru_articles_url_is_limited_by_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    seed_url = "https://habr.com/ru/articles/1076594/"
    seed_page = linkless_seed_page()
    assert len(seed_page.encode("utf-8")) > 2000
    assert "<a " not in seed_page
    monkeypatch.setattr("html2fb2.settings.CRAWL_MAX_PAGE_BYTES", 200)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=seed_page,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(CrawlLimitError, match="лимит размера страницы"):
            convert_source(seed_url, client=client, crawl=True)


def test_habr_crawl_seed_url_file_is_limited_by_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    freezetime(monkeypatch)
    seed_url = "https://habr.com/ru/articles/1076594/"
    url_file = tmp_path / "seed.url"
    url_file.write_text(
        f"[InternetShortcut]\nURL={seed_url}\n", encoding="utf-8"
    )
    seed_page = linkless_seed_page()
    assert len(seed_page.encode("utf-8")) > 2000
    assert "<a " not in seed_page
    monkeypatch.setattr("html2fb2.settings.CRAWL_MAX_PAGE_BYTES", 200)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=seed_page,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(CrawlLimitError, match="лимит размера страницы"):
            convert_source(url_file, client=client, crawl=True)


def test_habr_crawl_bare_ru_articles_seed_uses_link_hierarchy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    seed_url = "https://habr.com/ru/articles/1076594/"
    records: list[str] = []
    company_seed = make_habr_page(
        SEED_ID,
        SEED_TITLE,
        '<p>Старт. <a href="https://habr.com/ru/companies/macloud/articles/1076595/">A</a> '
        '<a href="https://habr.com/ru/companies/other/articles/999999/">Чужой</a></p>',
    )
    bare_seed = company_seed.replace(
        "https://habr.com/ru/companies/macloud/articles/1076594/",
        seed_url,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == seed_url:
            return httpx.Response(
                200,
                text=bare_seed,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://habr.com/ru/companies/macloud/articles/1076595/":
            return httpx.Response(
                200,
                text=make_habr_page("1076595", "Статья A", "<p>Текст A.</p>"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(seed_url, client=client, crawl=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    titles = [
        normalize_text("".join(section.xpath("./fb:title//text()", namespaces=NS)))
        for section in root.xpath("./fb:body/fb:section", namespaces=NS)
    ]
    assert titles == [SEED_TITLE, "Статья A"]
    assert records == [seed_url, "https://habr.com/ru/companies/macloud/articles/1076595/"]
    assert not any("999999" in url for url in records)


def test_cli_prints_collected_warnings_on_crawl_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    freezetime(monkeypatch)
    links_30 = " ".join(
        f'<a href="https://habr.com/ru/companies/macloud/articles/{900000 + index}/">D{index}</a>'
        for index in range(30)
    )
    seed_page = make_habr_page(
        SEED_ID,
        SEED_TITLE,
        '<p>Старт. '
        '<a href="https://habr.com/ru/companies/macloud/articles/1076595/">A</a> '
        '<a href="https://habr.com/ru/companies/macloud/articles/1076596/">B</a></p>',
    )
    page_b = make_habr_page(
        "1076596", "Статья B", f"<p>Ссылки: {links_30}</p>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = urlsplit(str(request.url)).path
        if path.endswith(f"/articles/{SEED_ID}/"):
            return httpx.Response(
                200,
                text=seed_page,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if path.endswith("/articles/1076595/"):
            return httpx.Response(500, text="server error", request=request)
        if path.endswith("/articles/1076596/"):
            return httpx.Response(
                200,
                text=page_b,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(
            200,
            text=make_habr_page("900001", "D", "<p>Текст.</p>"),
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    real_save = save_fb2
    output = tmp_path / "crawl.fb2"

    with make_client(handler) as client:
        def patched_save(
            source,
            output=None,
            *,
            crawl=False,
            images=False,
            image_hosts=None,
            warnings=None,
            **kwargs,
        ):
            return real_save(
                source,
                output,
                client=client,
                crawl=crawl,
                images=images,
                image_hosts=image_hosts,
                warnings=warnings,
                **kwargs,
            )

        monkeypatch.setattr("html2fb2.cli.save_fb2", patched_save)
        exit_code = main([SEED_URL, "-o", str(output), "--crawl"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "html2fb2: предупреждение:" in captured.err
    assert "Недоступна страница" in captured.err
    assert "1076595" in captured.err
    assert "html2fb2: ошибка:" in captured.err
    assert "лимит документов" in captured.err
    assert not output.exists()


def test_cli_crawl_unavailable_linked_page_writes_fb2_with_warning_and_keeps_other_content(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    freezetime(monkeypatch)
    available_url = "https://habr.com/ru/companies/macloud/articles/1076595/"
    unavailable_url = "https://habr.com/ru/companies/macloud/articles/1076596/"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == SEED_URL:
            return httpx.Response(
                200,
                text=load_fixture("habr_crawl_seed.html"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == available_url:
            return httpx.Response(
                200,
                text=make_habr_page("1076595", "Статья A", "<p>Текст A.</p>"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == unavailable_url:
            return httpx.Response(500, text="server error", request=request)
        return httpx.Response(404, text="not found", request=request)

    output = tmp_path / "crawl-offline.fb2"
    mock_client = make_client(handler)
    monkeypatch.setattr(
        httpx, "Client", lambda *args, **kwargs: mock_client
    )
    exit_code = main([SEED_URL, "-o", str(output), "--crawl"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert output.exists()
    xml = output.read_text(encoding="utf-8")
    assert xml.strip()
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    assert "Материал недоступен" in body_text
    assert "Текст A." in body_text
    assert unavailable_url in body_text
    body_hrefs = body.xpath(".//fb:a/@xlink:href", namespaces=NS)
    assert unavailable_url in body_hrefs
    assert captured.err.strip()
    assert "html2fb2: предупреждение:" in captured.err
    assert "Недоступна страница" in captured.err
    assert unavailable_url in captured.err


def test_habr_hosts_are_read_from_settings_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2.crawl import _is_habr_source
    from html2fb2.extract import (
        _parse_habr_article_url,
        _parse_habr_bare_article_id,
    )
    from html2fb2.images import _image_hosts_for_article

    mirror_article = "https://habr-mirror.example/ru/companies/test/articles/12345/"
    mirror_bare = "https://habr-mirror.example/ru/articles/12345/"
    assert _parse_habr_article_url(mirror_article) is None
    assert _parse_habr_bare_article_id(mirror_bare) is None
    assert not _is_habr_source(mirror_article)
    assert "habrastorage.org" not in _image_hosts_for_article(mirror_bare)

    with monkeypatch.context() as m:
        m.setattr(settings, "HABR_PAGE_HOSTS", frozenset({"habr-mirror.example"}))
        ref = _parse_habr_article_url(mirror_article)
        assert ref is not None
        assert ref.article_id == "12345"
        assert _parse_habr_bare_article_id(mirror_bare) == "12345"
        assert _is_habr_source(mirror_article)
        assert "habrastorage.org" in _image_hosts_for_article(mirror_bare)
        assert _parse_habr_bare_article_id("https://habr.com/ru/articles/12345/") is None
        assert not _is_habr_source("https://habr.com/ru/articles/12345/")
        habr_hosts = _image_hosts_for_article(
            "https://habr.com/ru/companies/test/articles/12345/"
        )
        assert "habrastorage.org" not in habr_hosts
        assert "habr.com" in habr_hosts

    assert _parse_habr_article_url(mirror_article) is None
    assert _parse_habr_bare_article_id("https://habr.com/ru/articles/12345/") == "12345"
    assert _is_habr_source("https://habr.com/ru/articles/12345/")
    assert "habrastorage.org" in _image_hosts_for_article(
        "https://www.habr.com/ru/companies/test/articles/12345/"
    )


def test_github_web_hosts_are_read_from_settings_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2.crawl import _parse_github_repo_url

    assert _parse_github_repo_url(
        "https://raw.githubusercontent.com/o/r/main/README.md"
    ) is None
    repo = _parse_github_repo_url("https://github.com/o/r")
    assert repo is not None
    assert repo.owner == "o"
    assert repo.repo == "r"
    with monkeypatch.context() as m:
        m.setattr(settings, "GITHUB_WEB_HOSTS", frozenset({"gh-mirror.example"}))
        mirror_repo = _parse_github_repo_url("https://gh-mirror.example/o/r")
        assert mirror_repo is not None
        assert mirror_repo.owner == "o"
        assert mirror_repo.repo == "r"
        assert _parse_github_repo_url("https://github.com/o/r") is None
    assert _parse_github_repo_url("https://github.com/o/r") is not None
