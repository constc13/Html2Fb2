from __future__ import annotations

import importlib.metadata
import os
from pathlib import Path

import httpx
import pytest
from lxml import etree

from html2fb2 import __version__, settings
from html2fb2.cli import build_parser
from html2fb2.convert import (
    ExtractionError,
    FetchError,
    SourceError,
    default_output_filename,
    fetch_html,
    html_to_fb2,
    is_http_url,
    resolve_output_path,
    save_fb2,
)
from html2fb2.settings import FB2_NS, XLINK_NS

from helpers import make_client

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_HTML = (FIXTURES / "pytex_article.html").read_text(encoding="utf-8")
FIXTURE_HTML_PATH = FIXTURES / "pytex_article.html"
ARTICLE_URL = "https://pytex.school/blog/agent-ready-repository?utm_source=test"


def test_version() -> None:
    assert __version__ == "0.1.0"
    assert importlib.metadata.version("html2fb2") == __version__


def test_user_agent_uses_package_version() -> None:
    assert settings.USER_AGENT.endswith(f"html2fb2/{__version__}")


def test_parser_accepts_url() -> None:
    args = build_parser().parse_args(["https://example.com/article"])
    assert args.source == "https://example.com/article"
    assert args.output is None


def test_parser_accepts_url_file_and_output() -> None:
    args = build_parser().parse_args(["In/article.url", "-o", "Out/custom.fb2"])
    assert args.source == "In/article.url"
    assert args.output == "Out/custom.fb2"


def test_parser_accepts_long_output_option() -> None:
    args = build_parser().parse_args(["https://example.com/article", "--output", "result.fb2"])
    assert args.output == "result.fb2"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("In/article.url", "article.fb2"),
        (
            "In/Подготовка репозитория к агентской разработке.url",
            "Подготовка репозитория к агентской разработке.fb2",
        ),
        ("https://pytex.school/blog/agent-ready-repository?utm_source=x", "agent-ready-repository.fb2"),
        ("https://example.com/blog/post.html?x=1", "post.fb2"),
        ("https://example.com/blog/", "blog.fb2"),
        ("https://example.com/", "example.com.fb2"),
        ("https://example.com/a/b%20c", "b c.fb2"),
        ("https://example.com/a:b", "a_b.fb2"),
    ],
)
def test_default_output_filename(source: str, expected: str) -> None:
    assert default_output_filename(source) == expected


def test_resolve_output_path_default(tmp_path: Path) -> None:
    result = resolve_output_path("In/article.url", out_dir=tmp_path / "Out")
    assert result == tmp_path / "Out" / "article.fb2"


def test_resolve_output_path_explicit_file(tmp_path: Path) -> None:
    output = tmp_path / "custom" / "book.fb2"
    assert resolve_output_path("https://example.com/a", output) == output


def test_resolve_output_path_existing_directory(tmp_path: Path) -> None:
    directory = tmp_path / "results"
    directory.mkdir()
    result = resolve_output_path("In/article.url", directory)
    assert result == directory / "article.fb2"


def test_resolve_output_path_directory_with_trailing_separator(tmp_path: Path) -> None:
    result = resolve_output_path("In/article.url", f"{tmp_path / 'newdir'}{os.sep}")
    assert result == tmp_path / "newdir" / "article.fb2"


def test_html_to_fb2_from_local_html_fixture() -> None:
    xml = html_to_fb2(FIXTURE_HTML_PATH)
    root = etree.fromstring(xml.encode("utf-8"))
    assert root.tag == f"{{{FB2_NS}}}FictionBook"
    assert "Подготовка репозитория к агентской разработке" in xml
    assert root.findtext(
        ".//{http://www.gribuser.ru/xml/fictionbook/2.0}src-url"
    ) == "https://pytex.school/blog/agent-ready-repository"


def test_html_to_fb2_loads_url_and_sends_user_agent() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            text=FIXTURE_HTML,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        xml = html_to_fb2(ARTICLE_URL, client=client)

    assert len(requests) == 1
    assert str(requests[0].url) == ARTICLE_URL
    user_agent = requests[0].headers.get("user-agent", "")
    assert "html2fb2" in user_agent
    assert f"html2fb2/{__version__}" in user_agent
    assert "Промпт для установки скиллов" in xml


def test_fetch_html_follows_redirects() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url) == "https://example.com/old":
            return httpx.Response(
                301,
                headers={"location": "https://example.com/new"},
                request=request,
            )
        return httpx.Response(200, text="<html><body>ok</body></html>", request=request)

    with make_client(handler) as client:
        html = fetch_html("https://example.com/old", client=client)
    assert html == "<html><body>ok</body></html>"
    assert seen == ["https://example.com/old", "https://example.com/new"]


def test_html_to_fb2_uses_final_redirect_url_as_base_and_src_url() -> None:
    page = (
        "<html><head><title>Гид</title></head><body><article>"
        "<h1>Гид</h1>"
        "<p>Текст со ссылкой <a href='related'>рядом</a>.</p>"
        "</article></body></html>"
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url == "https://example.com/legacy/start":
            return httpx.Response(
                301,
                headers={"location": "/articles/guides/current/"},
                request=request,
            )
        if url == "https://example.com/articles/guides/current/":
            return httpx.Response(
                200,
                text=page,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        xml = html_to_fb2("https://example.com/legacy/start", client=client)

    root = etree.fromstring(xml.encode("utf-8"))
    ns = {"fb": FB2_NS, "xlink": XLINK_NS}
    assert root.findtext(".//fb:src-url", namespaces=ns) == (
        "https://example.com/articles/guides/current/"
    )
    hrefs = root.xpath(".//fb:a/@xlink:href", namespaces=ns)
    assert hrefs == ["https://example.com/articles/guides/current/related"]
    assert seen == [
        "https://example.com/legacy/start",
        "https://example.com/articles/guides/current/",
    ]


def test_url_credentials_never_leak_into_errors_or_fb2() -> None:
    secret_url = "https://reader:very-secret@example.com/article"
    page = (
        "<html><head><title>Статья</title></head><body><article>"
        "<h1>Статья</h1><p>Текст со ссылкой <a href='next'>далее</a>.</p>"
        "</article></body></html>"
    )

    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable", request=request)

    with make_client(error_handler) as client:
        with pytest.raises(FetchError) as exc_info:
            fetch_html(secret_url, client=client)
    assert "very-secret" not in str(exc_info.value)
    assert "https://example.com/article" in str(exc_info.value)

    invalid_secret_url = "https://reader:very-secret@example.com:99999/article"
    with pytest.raises(SourceError) as exc_info:
        fetch_html(invalid_secret_url)
    assert "very-secret" not in str(exc_info.value)

    def page_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=page,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(page_handler) as client:
        xml = html_to_fb2(secret_url, client=client)
    assert "very-secret" not in xml
    root = etree.fromstring(xml.encode("utf-8"))
    ns = {"fb": FB2_NS, "xlink": XLINK_NS}
    assert root.findtext(".//fb:src-url", namespaces=ns) == (
        "https://example.com/article"
    )
    assert root.xpath(".//fb:a/@xlink:href", namespaces=ns) == [
        "https://example.com/next"
    ]
    assert "very-secret" not in (root.findtext(".//fb:id", namespaces=ns) or "")


def test_fetch_html_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="HTTP 404"):
            fetch_html("https://example.com/missing", client=client)


def test_fetch_html_server_error_message_contains_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError) as exc_info:
            fetch_html("https://example.com/article", client=client)
    message = str(exc_info.value)
    assert "HTTP 503" in message
    assert "https://example.com/article" in message


def test_fetch_html_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="таймаут"):
            fetch_html("https://example.com/slow", client=client, timeout=5)


def test_fetch_html_connect_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="Не удалось загрузить"):
            fetch_html("https://example.com/article", client=client)


def test_fetch_html_empty_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="   ", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="пустой"):
            fetch_html("https://example.com/empty", client=client)


def test_fetch_html_rejects_non_http_url() -> None:
    with pytest.raises(SourceError, match=r"HTTP\(S\)"):
        fetch_html("ftp://example.com/article")


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:notaport/article",
        "https://example.com:65536/article",
        "https://example.com:0/article",
        "https://xn--/article",
        "https://" + "a" * 64 + ".com/article",
        "https://exa\x00mple.com/article",
        "https://example.com/article\x00",
        "https://:80/article",
    ],
)
def test_fetch_html_rejects_invalid_host_or_port(url: str) -> None:
    assert not is_http_url(url)
    with pytest.raises(SourceError, match="хостом и портом"):
        fetch_html(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/article",
        "https://example.com:8443/article",
        "https://[::1]/article",
        "https://пример.рф/статья",
    ],
)
def test_is_http_url_accepts_valid_urls(url: str) -> None:
    assert is_http_url(url)


def test_fetch_html_invalid_url_from_transport_becomes_fetch_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("invalid URL generated during request")

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="Некорректный URL"):
            fetch_html("https://example.com/article", client=client)


def test_html_to_fb2_rejects_ftp_source() -> None:
    with pytest.raises(SourceError, match=r"HTTP\(S\)"):
        html_to_fb2("ftp://example.com/article")


def test_html_to_fb2_missing_url_file(tmp_path: Path) -> None:
    with pytest.raises(SourceError, match="не найден"):
        html_to_fb2(tmp_path / "missing.url")


def test_save_fb2_from_url_file_offline(tmp_path: Path) -> None:
    url = "https://pytex.school/blog/agent-ready-repository?utm_source=telegram&utm_medium=social"
    url_file = tmp_path / "In" / "Подготовка репозитория к агентской разработке.url"
    url_file.parent.mkdir()
    url_file.write_text(f"[InternetShortcut]\nURL={url}\n", encoding="utf-8")
    output = tmp_path / "Out" / "result.fb2"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            text=FIXTURE_HTML,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        saved = save_fb2(url_file, output=output, client=client)

    assert saved == output
    assert output.exists()
    assert seen == [url]
    xml = output.read_text(encoding="utf-8")
    root = etree.fromstring(xml.encode("utf-8"))
    ns = {"fb": FB2_NS}
    assert root.findtext(".//fb:src-url", namespaces=ns) == (
        "https://pytex.school/blog/agent-ready-repository"
    )
    assert "Промпт для независимого ревью" in xml
    assert list(output.parent.glob("*.tmp")) == []


def test_save_fb2_uses_default_out_directory_and_url_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    url_file = tmp_path / "In" / "Моя статья.url"
    url_file.parent.mkdir()
    url_file.write_text("[InternetShortcut]\nURL=https://example.com/blog/my-article\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=FIXTURE_HTML, request=request)

    with make_client(handler) as client:
        saved = save_fb2(url_file, client=client)

    assert saved == Path("Out") / "Моя статья.fb2"
    assert (tmp_path / "Out" / "Моя статья.fb2").exists()


def test_save_fb2_explicit_directory_output(tmp_path: Path) -> None:
    output_dir = tmp_path / "results"
    output_dir.mkdir()
    saved = save_fb2(FIXTURE_HTML_PATH, output=output_dir)
    assert saved == output_dir / "pytex_article.fb2"
    assert saved.exists()


def test_save_fb2_does_not_touch_existing_output_on_fetch_error(tmp_path: Path) -> None:
    output = tmp_path / "book.fb2"
    output.write_text("old content", encoding="utf-8")
    url_file = tmp_path / "article.url"
    url_file.write_text("[InternetShortcut]\nURL=https://example.com/article\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error", request=request)

    with make_client(handler) as client:
        with pytest.raises(FetchError, match="HTTP 500"):
            save_fb2(url_file, output=output, client=client)

    assert output.read_text(encoding="utf-8") == "old content"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["article.url", "book.fb2"]


def test_save_fb2_creates_no_file_on_extraction_error(tmp_path: Path) -> None:
    output = tmp_path / "Out" / "book.fb2"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><body><nav>Меню</nav><footer>Подвал</footer></body></html>",
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(ExtractionError):
            save_fb2("https://example.com/empty", output=output, client=client)

    assert not output.exists()
    assert not output.parent.exists()


def test_save_fb2_creates_no_file_on_source_error(tmp_path: Path) -> None:
    url_file = tmp_path / "bad.url"
    url_file.write_text("[InternetShortcut]\nURL=ftp://example.com/a\n", encoding="utf-8")
    output = tmp_path / "book.fb2"
    with pytest.raises(SourceError):
        save_fb2(url_file, output=output)
    assert not output.exists()


def test_save_fb2_invalid_url_does_not_create_or_touch_output(tmp_path: Path) -> None:
    output = tmp_path / "Out" / "book.fb2"
    with pytest.raises(SourceError):
        save_fb2("https://example.com:notaport/article", output=output)
    assert not output.exists()
    assert not output.parent.exists()
    output.parent.mkdir()
    output.write_text("old content", encoding="utf-8")
    with pytest.raises(SourceError):
        save_fb2("https://xn--/article", output=output)
    assert output.read_text(encoding="utf-8") == "old content"
    assert sorted(path.name for path in output.parent.iterdir()) == ["book.fb2"]


def test_save_fb2_writes_utf8_with_xml_declaration(tmp_path: Path) -> None:
    output = tmp_path / "book.fb2"
    save_fb2(FIXTURE_HTML_PATH, output=output)
    raw = output.read_bytes()
    assert raw.startswith(b'<?xml version="1.0" encoding="utf-8"?>\n')
    text = raw.decode("utf-8")
    assert "<first-name>Артём</first-name>" in text
    assert "<last-name>Шумейко</last-name>" in text
    assert raw.endswith(b"\n")


def test_convert_source_reads_default_timeout_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2 import settings
    from html2fb2.convert import convert_source

    default_timeout = settings.DEFAULT_TIMEOUT
    seen: list[float | None] = []
    page = (
        "<html><head><title>Статья</title></head><body><article>"
        "<h1>Статья</h1><p>Текст статьи.</p>"
        "</article></body></html>"
    )

    def fake_fetch(target: str, *, timeout: float | None = None, client=None) -> str:
        seen.append(timeout)
        return page

    monkeypatch.setattr("html2fb2.fetch.fetch_html", fake_fetch)
    with monkeypatch.context() as m:
        m.setattr(settings, "DEFAULT_TIMEOUT", 7.5)
        convert_source("https://example.com/article")
        convert_source("https://example.com/article", timeout=12.0)
    convert_source("https://example.com/article")
    assert seen == [7.5, 12.0, default_timeout]


def test_wrappers_resolve_default_timeout_dynamically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from html2fb2 import settings
    from html2fb2.crawl import ConversionResult

    seen: list[float | None] = []

    def fake_convert(source, *, timeout=None, **kwargs):
        seen.append(timeout)
        return ConversionResult("<FictionBook/>", [])

    monkeypatch.setattr("html2fb2.convert.convert_source", fake_convert)
    with monkeypatch.context() as m:
        m.setattr(settings, "DEFAULT_TIMEOUT", 7.5)
        html_to_fb2("https://example.com/article")
        save_fb2("https://example.com/article", tmp_path / "out.fb2")
        html_to_fb2("https://example.com/article", timeout=12.0)
    assert seen == [7.5, 7.5, 12.0]


def test_fetch_html_document_reads_default_timeout_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2 import settings
    from html2fb2.fetch import _fetch_html_document

    recorded: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request.extensions["timeout"]["read"])
        return httpx.Response(
            200,
            text="<html>ok</html>",
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with monkeypatch.context() as m:
        m.setattr(settings, "DEFAULT_TIMEOUT", 7.5)
        with make_client(handler) as client:
            html, final_url = _fetch_html_document(
                "https://example.com/article", client=client
            )
    assert html == "<html>ok</html>"
    assert final_url == "https://example.com/article"
    assert recorded == [7.5]

    def slow_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    with monkeypatch.context() as m:
        m.setattr(settings, "DEFAULT_TIMEOUT", 7.5)
        with make_client(slow_handler) as client:
            with pytest.raises(FetchError, match="7.5 с"):
                _fetch_html_document("https://example.com/slow", client=client)
