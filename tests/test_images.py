from __future__ import annotations

import base64
import time
from pathlib import Path

import httpx
import pytest
from lxml import etree

from html2fb2 import settings
from html2fb2.convert import (
    convert_source,
    html_to_fb2,
)
from html2fb2.settings import FB2_NS, XLINK_NS

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
XSD_PATH = ROOT / ".opencode" / "skills" / "fb-skill" / "references" / "fb21.xsd"
XLINK_XSD_PATH = XSD_PATH.with_name("xlink.xsd")
NS = {"fb": FB2_NS, "xlink": XLINK_NS}
PAGE_URL = "https://example.com/article"
GITHUB_URL = "https://github.com/justxor/Harness_ru"
GITHUB_RAW = "https://raw.githubusercontent.com/justxor/Harness_ru/main"
JPG = (FIXTURES / "img_small.jpg").read_bytes()
PNG = (FIXTURES / "img_small.png").read_bytes()
GIF = (FIXTURES / "img_small.gif").read_bytes()
SVG = (FIXTURES / "img_vector.svg").read_bytes()
WEBP = (FIXTURES / "img_modern.webp").read_bytes()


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


def make_page(
    body: str, title: str = "Статья с картинками", canonical: str = PAGE_URL
) -> str:
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<title>{title}</title>
<link rel="canonical" href="{canonical}">
<meta property="og:title" content="{title}">
<meta property="og:url" content="{canonical}">
</head><body><article><h1>{title}</h1>{body}</article></body></html>
"""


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


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def image_response(data: bytes, content_type: str, request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        content=data,
        headers={"content-type": content_type},
        request=request,
    )


def test_images_are_opt_in_and_default_makes_only_page_request() -> None:
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(str(request.url))
        return httpx.Response(
            200,
            text=make_page('<p>Текст <img src="/img/a.jpg" alt="Фото A"> после</p>'),
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )

    with make_client(handler) as client:
        xml = html_to_fb2(PAGE_URL, client=client)
    assert records == [PAGE_URL]
    assert "<binary" not in xml
    assert "<image" not in xml
    validate_against_xsd(xml)


def test_images_embed_jpeg_png_gif_picture_srcset_dedup_and_skip_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            body = (
                '<p>Текст до <img src="/img/a.jpg" alt="Фото A"> после.</p>'
                "<figure><picture>"
                '<source srcset="/img/small.png 100w, /img/big.png 500w">'
                '<img src="/img/small.png" alt="Схема">'
                "</picture><figcaption>Подпись схемы</figcaption></figure>"
                '<p><img src="/img/a.gif" alt="Гиф"></p>'
                '<p><img src="/img/vec.svg" alt="Вектор"></p>'
                '<p><img src="/img/mod.webp" alt="Вебер"></p>'
                '<p><img src="https://cdn.other.example/x.jpg" alt="CDN"></p>'
                '<p><img src="/img/a.jpg" alt="Фото A2"></p>'
            )
            return httpx.Response(
                200,
                text=make_page(body),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://example.com/img/a.jpg":
            return image_response(JPG, "image/jpeg", request)
        if url == "https://example.com/img/big.png":
            return image_response(PNG, "image/png", request)
        if url == "https://example.com/img/small.png":
            return image_response(PNG, "image/png", request)
        if url == "https://example.com/img/a.gif":
            return image_response(GIF, "image/gif", request)
        if url == "https://example.com/img/vec.svg":
            return image_response(SVG, "image/svg+xml", request)
        if url == "https://example.com/img/mod.webp":
            return image_response(WEBP, "image/webp", request)
        if url == "https://cdn.other.example/x.jpg":
            return image_response(JPG, "image/jpeg", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    xml = result.xml
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert records == [
        PAGE_URL,
        "https://example.com/img/a.jpg",
        "https://example.com/img/big.png",
        "https://example.com/img/a.gif",
        "https://example.com/img/vec.svg",
        "https://example.com/img/mod.webp",
    ]
    assert records.count("https://example.com/img/a.jpg") == 1
    assert "https://cdn.other.example/x.jpg" not in records
    assert "https://example.com/img/small.png" not in records

    binaries = root.xpath("./fb:binary", namespaces=NS)
    assert len(binaries) == 3
    by_id = {
        binary.get("id"): (binary.get("content-type"), base64.b64decode(binary.text or ""))
        for binary in binaries
    }
    assert set(content_type for content_type, _ in by_id.values()) == {
        "image/jpeg",
        "image/png",
        "image/gif",
    }
    images = root.xpath(".//fb:image", namespaces=NS)
    assert len(images) == 4
    for image in images:
        href = image.get(f"{{{XLINK_NS}}}href")
        assert href is not None and href.startswith("#")
        assert href[1:] in by_id
    decoded = [data for _, data in by_id.values()]
    assert any(data.startswith(b"\xff\xd8\xff") for data in decoded)
    assert any(data.startswith(b"\x89PNG\r\n\x1a\n") for data in decoded)
    assert any(data.startswith(b"GIF89a") for data in decoded)

    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    for alt in ("Вектор", "Вебер", "CDN", "Подпись схемы"):
        assert alt in body_text
    image_alts = [image.get("alt") for image in images]
    assert "Фото A" in image_alts
    assert "Фото A2" in image_alts
    assert "Схема" in image_alts
    assert "Гиф" in image_alts
    assert any("неподдерживаемый тип image/svg+xml" in warning for warning in result.warnings)
    assert any("неподдерживаемый тип image/webp" in warning for warning in result.warnings)
    assert any("cdn.other.example" in warning for warning in result.warnings)


def test_image_over_per_file_limit_is_skipped_and_next_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    too_large = b"\xff\xd8\xff\xe0" + b"0" * settings.IMAGE_MAX_BYTES

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    '<p><img src="/img/huge.jpg" alt="Большая"></p>'
                    '<p><img src="/img/good.png" alt="Хорошая"></p>'
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://example.com/img/huge.jpg":
            return image_response(too_large, "image/jpeg", request)
        if url == "https://example.com/img/good.png":
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 1
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Большая" in body_text
    assert any("превышен лимит" in warning for warning in result.warnings)


def test_total_image_budget_stops_further_downloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    monkeypatch.setattr("html2fb2.settings.IMAGE_MAX_TOTAL_BYTES", len(PNG) * 2)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            body = "".join(
                f'<p><img src="/img/p{i}.png" alt="Картинка {i}"></p>'
                for i in range(1, 5)
            )
            return httpx.Response(
                200,
                text=make_page(body),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url.startswith("https://example.com/img/p") and url.endswith(".png"):
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert records == [
        PAGE_URL,
        "https://example.com/img/p1.png",
        "https://example.com/img/p2.png",
    ]
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 2
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Картинка 3" in body_text
    assert "Картинка 4" in body_text
    assert any("общий лимит" in warning for warning in result.warnings)


def test_image_count_budget_stops_further_downloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    monkeypatch.setattr("html2fb2.settings.IMAGE_MAX_COUNT", 2)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            body = "".join(
                f'<p><img src="/img/p{i}.png" alt="Картинка {i}"></p>'
                for i in range(1, 4)
            )
            return httpx.Response(
                200,
                text=make_page(body),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url.startswith("https://example.com/img/p"):
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert len([url for url in records if "/img/" in url]) == 2
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 2
    assert any("лимит изображений" in warning for warning in result.warnings)


def test_github_relative_image_is_resolved_and_external_cdn_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{GITHUB_RAW}/README.md":
            return httpx.Response(
                200,
                text=(
                    "# README\n\n"
                    "![Схема](docs/diagram.png)\n\n"
                    "![Внешняя](https://cdn.example.com/cdn.png)\n"
                ),
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        if url == f"{GITHUB_RAW}/docs/diagram.png":
            return image_response(PNG, "image/png", request)
        if url == "https://cdn.example.com/cdn.png":
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(GITHUB_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert records == [
        f"{GITHUB_RAW}/README.md",
        f"{GITHUB_RAW}/docs/diagram.png",
    ]
    binaries = root.xpath("./fb:binary", namespaces=NS)
    assert len(binaries) == 1
    assert binaries[0].get("content-type") == "image/png"
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Внешняя" in body_text
    assert any("cdn.example.com" in warning for warning in result.warnings)


def test_habr_builtin_cdn_hosts_are_allowed_for_habr_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    url = "https://habr.com/ru/companies/macloud/articles/700100/"
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_url = str(request.url)
        records.append(request_url)
        if request_url == url:
            return httpx.Response(
                200,
                text=make_page(
                    '<p><img src="https://habrastorage.org/getpro/a.png" alt="Хранилище">'
                    '<img src="https://cdn.habrastorage.org/b.png" alt="CDN хранилища"></p>',
                    canonical=url,
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if request_url in {
            "https://habrastorage.org/getpro/a.png",
            "https://cdn.habrastorage.org/b.png",
        }:
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(url, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 2
    assert records == [
        url,
        "https://habrastorage.org/getpro/a.png",
        "https://cdn.habrastorage.org/b.png",
    ]
    assert not any("не разрешён" in warning for warning in result.warnings)


def test_image_host_flag_extends_allowlist_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    '<p><img src="https://custom.example/a.png" alt="Кастом">'
                    '<img src="https://www.custom.example/b.png" alt="Поддомен"></p>'
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://custom.example/a.png":
            return image_response(PNG, "image/png", request)
        if url == "https://www.custom.example/b.png":
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(
            PAGE_URL,
            client=client,
            images=True,
            image_hosts=["custom.example"],
        )

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 1
    assert records == [PAGE_URL, "https://custom.example/a.png"]
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Поддомен" in body_text
    assert any("www.custom.example" in warning for warning in result.warnings)

    records.clear()
    with make_client(handler) as client:
        without_flag = convert_source(PAGE_URL, client=client, images=True)
    assert len(parse_fb2(without_flag.xml).xpath("./fb:binary", namespaces=NS)) == 0
    assert "https://custom.example/a.png" not in records
    assert any("custom.example" in warning for warning in without_flag.warnings)


def test_image_signature_is_primary_for_generic_or_missing_mime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    '<p><img src="/img/octet.png" alt="Октет"></p>'
                    '<p><img src="/img/none.jpg" alt="Без MIME"></p>'
                    '<p><img src="/img/mismatch.png" alt="Подмена"></p>'
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://example.com/img/octet.png":
            return image_response(PNG, "application/octet-stream", request)
        if url == "https://example.com/img/none.jpg":
            return httpx.Response(
                200,
                content=JPG,
                request=request,
            )
        if url == "https://example.com/img/mismatch.png":
            return image_response(PNG, "image/jpeg", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    binaries = root.xpath("./fb:binary", namespaces=NS)
    assert [binary.get("content-type") for binary in binaries] == [
        "image/png",
        "image/jpeg",
    ]
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Подмена" in body_text
    assert any("не совпадает с сигнатурой" in warning for warning in result.warnings)


def test_image_requests_respect_domain_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps, clock = freezetime(monkeypatch)
    timestamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        timestamps.append(clock[0])
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    "".join(
                        f'<p><img src="/img/p{i}.png" alt="P{i}"></p>'
                        for i in range(1, 4)
                    )
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url.startswith("https://example.com/img/p") and url.endswith(".png"):
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        convert_source(PAGE_URL, client=client, images=True)

    assert sleeps == [1.0, 1.0]
    image_times = timestamps[1:]
    assert image_times == [0.0, 1.0, 2.0]


def test_image_alt_is_preserved_only_with_images_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    '<p>Абзац <img src="/img/a.png" alt="Альт абзаца"> конец.</p>'
                    '<figure><img src="/img/a.png" alt="Альт фигуры">'
                    "<figcaption>Подпись</figcaption></figure>"
                    '<ul><li>Пункт <img src="/img/a.png" alt="Альт списка"></li></ul>'
                    "<table><tr><th>Колонка</th></tr>"
                    '<tr><td><img src="/img/a.png" alt="Альт таблицы"></td></tr></table>'
                    '<p><a href="https://example.org/link">'
                    '<img src="/img/a.png" alt="Альт ссылки"></a></p>'
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == "https://example.com/img/a.png":
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    alts = (
        "Альт абзаца",
        "Альт фигуры",
        "Альт списка",
        "Альт таблицы",
        "Альт ссылки",
    )

    with make_client(handler) as client:
        without_images = convert_source(PAGE_URL, client=client)
    assert records == [PAGE_URL]
    root_without = parse_fb2(without_images.xml)
    assert root_without.xpath(".//fb:image | .//fb:binary", namespaces=NS) == []
    text_without = normalize_text(
        "".join(root_without.xpath("./fb:body//text()", namespaces=NS))
    )
    for alt in alts:
        assert alt not in text_without

    records.clear()
    with make_client(handler) as client:
        with_images = convert_source(PAGE_URL, client=client, images=True)
    validate_against_xsd(with_images.xml)
    root = parse_fb2(with_images.xml)
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 1
    assert records == [PAGE_URL, "https://example.com/img/a.png"]
    text_with = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    image_alts = root.xpath(".//fb:image/@alt", namespaces=NS)
    combined = text_with + " " + " ".join(image_alts)
    for alt in alts:
        assert alt in combined


def test_image_only_in_table_is_not_downloaded_with_images_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    media_url = "https://example.com/img/table.png"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    "<table><tr><th>Колонка</th></tr>"
                    '<tr><td><img src="/img/table.png" alt="Альт таблицы">'
                    "</td></tr></table>"
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == media_url:
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert records == [PAGE_URL]
    assert media_url not in records
    assert root.xpath("./fb:binary | .//fb:image", namespaces=NS) == []
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Альт таблицы" in body_text
    assert not any("изображение" in warning for warning in result.warnings)


def test_same_image_url_in_paragraph_and_table_downloaded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    media_url = "https://example.com/img/a.png"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == PAGE_URL:
            return httpx.Response(
                200,
                text=make_page(
                    '<p>Абзац <img src="/img/a.png" alt="Альт абзаца"> конец.</p>'
                    "<table><tr><td>"
                    '<img src="/img/a.png" alt="Альт таблицы">'
                    "</td></tr></table>"
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if url == media_url:
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(PAGE_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert records == [PAGE_URL, media_url]
    assert records.count(media_url) == 1
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 1
    assert root.xpath(".//fb:p//fb:image", namespaces=NS)
    image_alts = root.xpath(".//fb:image/@alt", namespaces=NS)
    assert "Альт абзаца" in image_alts
    body_text = normalize_text("".join(root.xpath("./fb:body//text()", namespaces=NS)))
    assert "Альт таблицы" in body_text


def test_markdown_nested_image_in_link_warns_and_preserves_alt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    records: list[str] = []
    readme = (
        "# README\n\n"
        "[![Лого SVG](docs/logo.svg)](https://example.org/logo)\n\n"
        "[![Лого PNG](docs/logo.png)](https://example.org/pic)\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == f"{GITHUB_RAW}/README.md":
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        if url == f"{GITHUB_RAW}/docs/logo.svg":
            return image_response(SVG, "image/svg+xml", request)
        if url == f"{GITHUB_RAW}/docs/logo.png":
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        result = convert_source(GITHUB_URL, client=client, images=True)

    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 1
    links = root.xpath(".//fb:body//fb:a", namespaces=NS)
    by_href = {
        link.get(f"{{{XLINK_NS}}}href"): link for link in links
    }
    svg_link = by_href["https://example.org/logo"]
    assert "Лого SVG" in normalize_text("".join(svg_link.itertext()))
    png_link = by_href["https://example.org/pic"]
    assert png_link.xpath(".//fb:image", namespaces=NS)
    assert any("docs/logo.svg" in warning for warning in result.warnings)
    assert any("неподдерживаемый тип image/svg+xml" in warning for warning in result.warnings)


def test_image_hosts_read_site_sets_from_settings_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2.images import _image_hosts_for_article

    assert "raw.githubusercontent.com" in _image_hosts_for_article(
        "https://github.com/o/r"
    )
    with monkeypatch.context() as m:
        m.setattr(
            settings,
            "IMAGE_HOSTS_BY_SITE",
            {
                **settings.IMAGE_HOSTS_BY_SITE,
                "github": frozenset({"github.com", "gh-cdn.example"}),
            },
        )
        hosts = _image_hosts_for_article("https://github.com/o/r")
        assert "gh-cdn.example" in hosts
        assert "raw.githubusercontent.com" not in hosts
    assert "raw.githubusercontent.com" in _image_hosts_for_article(
        "https://github.com/o/r"
    )


def test_image_fetch_error_warning_redacts_url_userinfo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from html2fb2.fetch import _display_url

    freezetime(monkeypatch)
    page_url = "https://habr.com/ru/companies/macloud/articles/700100/"
    image_url = "https://user:secretpass@habrastorage.org/img/cred-test.png"
    error_messages: list[str] = []
    records: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        records.append(url)
        if url == page_url:
            return httpx.Response(
                200,
                text=make_page(
                    f'<p><img src="{image_url}" alt="Секрет"></p>',
                    canonical=page_url,
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        message = f"connect failed for {image_url}"
        error_messages.append(message)
        raise httpx.ConnectError(message)

    with make_client(handler) as client:
        result = convert_source(page_url, client=client, images=True)

    validate_against_xsd(result.xml)
    assert records == [page_url, "https://habrastorage.org/img/cred-test.png"]
    assert len(error_messages) == 1
    assert "secretpass" in error_messages[0]
    assert "secretpass" in str(httpx.ConnectError(error_messages[0]))
    assert "secretpass" not in _display_url(error_messages[0])
    warnings_text = "\n".join(result.warnings)
    assert "secretpass" not in warnings_text
    assert any(
        "ошибка загрузки" in warning and "cred-test.png" in warning
        for warning in result.warnings
    )


def test_image_redirect_limit_reads_crawl_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freezetime(monkeypatch)
    page_url = "https://habr.com/ru/companies/macloud/articles/700100/"
    start_url = "https://habrastorage.org/img/start.png"
    hop1_url = "https://habrastorage.org/img/hop1.png"
    hop2_url = "https://habrastorage.org/img/hop2.png"
    final_url = "https://habrastorage.org/img/final.png"
    image_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == page_url:
            return httpx.Response(
                200,
                text=make_page(
                    f'<p><img src="{start_url}" alt="Цепочка"></p>',
                    canonical=page_url,
                ),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        image_requests.append(url)
        if url == start_url:
            return httpx.Response(
                302, headers={"location": hop1_url}, request=request
            )
        if url == hop1_url:
            return httpx.Response(
                302, headers={"location": hop2_url}, request=request
            )
        if url == hop2_url:
            return httpx.Response(
                302, headers={"location": final_url}, request=request
            )
        if url == final_url:
            return image_response(PNG, "image/png", request)
        return httpx.Response(404, text="not found", request=request)

    with make_client(handler) as client:
        with monkeypatch.context() as m:
            m.setattr(settings, "CRAWL_MAX_REDIRECTS", 1)
            limited = convert_source(page_url, client=client, images=True)

    validate_against_xsd(limited.xml)
    assert image_requests == [start_url, hop1_url]
    assert any("слишком много редиректов" in w for w in limited.warnings)
    assert len(parse_fb2(limited.xml).xpath("./fb:binary", namespaces=NS)) == 0
    assert settings.CRAWL_MAX_REDIRECTS == 5

    image_requests.clear()
    with make_client(handler) as client:
        full = convert_source(page_url, client=client, images=True)

    validate_against_xsd(full.xml)
    assert image_requests == [start_url, hop1_url, hop2_url, final_url]
    assert len(parse_fb2(full.xml).xpath("./fb:binary", namespaces=NS)) == 1
    assert not any("слишком много редиректов" in w for w in full.warnings)
