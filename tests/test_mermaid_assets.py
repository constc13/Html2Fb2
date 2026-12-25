from __future__ import annotations

import base64
import hashlib
import io
import re
from pathlib import Path

import httpx
import pytest
from lxml import etree

from html2fb2.convert import convert_source
from html2fb2.mermaid_assets import MERMAID_ASSETS
from html2fb2.model import Article, Book, CodeBlock, Paragraph, Text
from html2fb2.render import render_book_fb2, render_fb2
from html2fb2.settings import FB2_NS, XLINK_NS

from helpers import (
    load_fb_script,
    load_fixture,
    normalize_text,
    parse_fb2,
    validate_against_xsd,
)

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "html2fb2" / "assets" / "mermaid"
NS = {"fb": FB2_NS, "xlink": XLINK_NS}
REPO_URL = "https://github.com/justxor/Harness_ru"
RAW_README = "https://raw.githubusercontent.com/justxor/Harness_ru/main/README.md"

validate_fb2 = load_fb_script("validate_fb2")


def fixture_mermaid_blocks() -> list[str]:
    text = load_fixture("harness_mermaid_readme.md")
    blocks = re.findall(r"```mermaid\r?\n(.*?)```", text, re.S)
    assert len(blocks) == 12
    return [
        block.replace("\r\n", "\n").replace("\r", "\n").strip()
        for block in blocks
    ]


def readme_client(records: list[str]) -> httpx.Client:
    readme = load_fixture("harness_mermaid_readme.md")

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(str(request.url))
        if str(request.url) == RAW_README:
            return httpx.Response(
                200,
                text=readme,
                headers={"content-type": "text/markdown; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, text="not found", request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def make_article(blocks: list, title: str = "Mermaid") -> Article:
    return Article(
        title=title,
        author="Author",
        published=None,
        published_text="",
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/mermaid",
        annotation=None,
        blocks=blocks,
    )


def test_mermaid_fixture_blocks_are_registered_and_assets_are_png() -> None:
    blocks = fixture_mermaid_blocks()
    digests = {
        hashlib.sha256(block.encode("utf-8")).hexdigest() for block in blocks
    }
    assert len(digests) == 12
    assert set(MERMAID_ASSETS) == digests
    assert len(list(ASSETS.glob("*.png"))) == 12
    for digest in digests:
        filename, alt = MERMAID_ASSETS[digest]
        assert filename == f"{digest}.png"
        assert alt
        data = (ASSETS / filename).read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n")


def test_harness_mermaid_readme_renders_all_diagrams_as_embedded_png() -> None:
    records: list[str] = []
    with readme_client(records) as client:
        result = convert_source(REPO_URL, client=client, images=False)
    xml = result.xml
    validate_against_xsd(xml)
    tree = etree.parse(io.BytesIO(xml.encode("utf-8")))
    assert validate_fb2.check_references(tree) == []
    root = parse_fb2(xml)

    assert records == [RAW_README]
    body = root.find("./fb:body", namespaces=NS)
    assert body is not None
    body_text = normalize_text("".join(body.itertext()))
    assert "flowchart" not in body_text
    assert "stateDiagram" not in body_text
    for block in fixture_mermaid_blocks():
        first_line = block.splitlines()[0]
        assert first_line in ("flowchart TD", "flowchart LR", "stateDiagram-v2")
        for line in block.splitlines()[1:]:
            if line.strip():
                assert line.strip() not in body_text

    binaries = root.xpath("./fb:binary", namespaces=NS)
    assert len(binaries) == 12
    by_id = {
        binary.get("id"): (
            binary.get("content-type"),
            base64.b64decode(binary.text or ""),
        )
        for binary in binaries
    }
    assert len(by_id) == 12
    assert {content_type for content_type, _ in by_id.values()} == {"image/png"}

    images = root.xpath("./fb:body//fb:image", namespaces=NS)
    assert len(images) == 12
    digests = [
        hashlib.sha256(block.encode("utf-8")).hexdigest()
        for block in fixture_mermaid_blocks()
    ]
    assert len({image.get(f"{{{XLINK_NS}}}href") for image in images}) == 12
    for image, digest in zip(images, digests):
        href = image.get(f"{{{XLINK_NS}}}href")
        assert href is not None and href.startswith("#")
        filename, alt = MERMAID_ASSETS[digest]
        assert image.get("alt") == alt
        content_type, data = by_id[href[1:]]
        assert content_type == "image/png"
        assert data == (ASSETS / filename).read_bytes()

    assert root.xpath("./fb:body//fb:poem//fb:code", namespaces=NS) == []


def test_harness_mermaid_readme_embeds_with_images_flag() -> None:
    records: list[str] = []
    with readme_client(records) as client:
        result = convert_source(REPO_URL, client=client, images=True)
    validate_against_xsd(result.xml)
    root = parse_fb2(result.xml)
    assert records == [RAW_README]
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 12
    assert len(root.xpath("./fb:body//fb:image", namespaces=NS)) == 12


def test_missing_mermaid_asset_falls_back_to_poem_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = fixture_mermaid_blocks()[0]
    digest = hashlib.sha256(block.encode("utf-8")).hexdigest()
    _, alt = MERMAID_ASSETS[digest]
    with monkeypatch.context() as m:
        m.setitem(MERMAID_ASSETS, digest, ("missing-mermaid-test.png", alt))

        xml = render_fb2(make_article([CodeBlock(block)]))
        validate_against_xsd(xml)
        root = parse_fb2(xml)
        assert root.xpath("./fb:body//fb:image", namespaces=NS) == []
        assert root.xpath("./fb:binary", namespaces=NS) == []
        lines = root.xpath("./fb:body//fb:poem//fb:code/text()", namespaces=NS)
        assert block.splitlines()[0] in lines
        second = block.splitlines()[1]
        stripped = second.lstrip(" ")
        indent = len(second) - len(stripped)
        assert lines[1] == "\u00b7" * indent + stripped

    restored = render_fb2(make_article([CodeBlock(block)]))
    restored_root = parse_fb2(restored)
    assert len(restored_root.xpath("./fb:body//fb:image", namespaces=NS)) == 1


def test_unknown_mermaid_block_stays_poem_text() -> None:
    source = "flowchart TD\n  A --> B"
    xml = render_fb2(make_article([CodeBlock(source)]))
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert root.xpath("./fb:body//fb:image", namespaces=NS) == []
    assert root.xpath("./fb:binary", namespaces=NS) == []
    lines = root.xpath("./fb:body//fb:poem//fb:code/text()", namespaces=NS)
    assert "flowchart TD" in lines
    assert lines[1] == "\u00b7\u00b7A --> B"


def test_mermaid_hash_normalizes_line_endings_and_surrounding_whitespace() -> None:
    block = fixture_mermaid_blocks()[2]
    variant = "\r\n" + block.replace("\n", "\r\n") + "\r\n\r\n"
    xml = render_fb2(make_article([CodeBlock(variant)]))
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    images = root.xpath("./fb:body//fb:image", namespaces=NS)
    assert len(images) == 1
    assert images[0].get("alt") == "Схема 3. Контур управления агентом"
    assert len(root.xpath("./fb:binary", namespaces=NS)) == 1


def test_book_rendering_embeds_mermaid_diagrams() -> None:
    blocks = fixture_mermaid_blocks()
    book = Book(
        title="Book",
        authors=["Author"],
        lang="ru",
        genre="comp_programming",
        source_url="https://example.com/book",
        chapters=[
            make_article([CodeBlock(blocks[0])], title="Part 1"),
            make_article(
                [Paragraph([Text("Text.")]), CodeBlock(blocks[1])],
                title="Part 2",
            ),
        ],
    )
    xml = render_book_fb2(book)
    validate_against_xsd(xml)
    root = parse_fb2(xml)
    assert len(root.xpath("./fb:body//fb:image", namespaces=NS)) == 2
    binaries = root.xpath("./fb:binary", namespaces=NS)
    assert len(binaries) == 2
    assert {binary.get("content-type") for binary in binaries} == {"image/png"}
    assert not root.xpath("./fb:body//fb:poem//fb:code[text()='flowchart TD']", namespaces=NS)
