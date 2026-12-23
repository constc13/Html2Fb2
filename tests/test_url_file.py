from pathlib import Path

import pytest

from html2fb2.convert import SourceError, read_url_file


def write_file(path: Path, content: str | bytes, encoding: str = "utf-8") -> Path:
    if isinstance(content, str):
        path.write_bytes(content.encode(encoding))
    else:
        path.write_bytes(content)
    return path


def test_read_url_file_utf8(tmp_path: Path) -> None:
    url = "https://example.com/article?id=1&lang=ru"
    path = write_file(
        tmp_path / "статья.url",
        f"[{{000214A0-0000-0000-C000-000000000046}}]\nProp3=19,11\n[InternetShortcut]\nIDList=\nURL={url}\n",
    )
    assert read_url_file(path) == url


def test_read_url_file_utf8_bom(tmp_path: Path) -> None:
    url = "https://example.com/article"
    content = f"[InternetShortcut]\r\nURL={url}\r\n".encode("utf-8-sig")
    path = write_file(tmp_path / "bom.url", content)
    assert read_url_file(path) == url


def test_read_url_file_cp1251_fallback(tmp_path: Path) -> None:
    url = "https://example.com/статья"
    content = f"[InternetShortcut]\r\nURL={url}\r\n".encode("cp1251")
    path = write_file(tmp_path / "cp1251.url", content)
    assert read_url_file(path) == url


def test_read_url_file_utf16(tmp_path: Path) -> None:
    url = "https://example.com/article"
    content = f"[InternetShortcut]\r\nURL={url}\r\n".encode("utf-16")
    path = write_file(tmp_path / "utf16.url", content)
    assert read_url_file(path) == url


def test_read_url_file_key_and_section_are_case_insensitive(tmp_path: Path) -> None:
    path = write_file(
        tmp_path / "case.url",
        "[internetshortcut]\nurl = https://example.com/a\n",
    )
    assert read_url_file(path) == "https://example.com/a"


def test_read_url_file_ignores_url_in_other_section(tmp_path: Path) -> None:
    path = write_file(
        tmp_path / "other.url",
        "[InternetShortcut]\nIconFile=x.ico\n[Other]\nURL=https://example.com/wrong\n",
    )
    with pytest.raises(SourceError, match="не указан URL"):
        read_url_file(path)


def test_read_url_file_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SourceError, match="не найден"):
        read_url_file(tmp_path / "missing.url")


def test_read_url_file_missing_section(tmp_path: Path) -> None:
    path = write_file(tmp_path / "no-section.url", "URL=https://example.com\n")
    with pytest.raises(SourceError, match=r"\[InternetShortcut\]"):
        read_url_file(path)


def test_read_url_file_empty_url(tmp_path: Path) -> None:
    path = write_file(tmp_path / "empty.url", "[InternetShortcut]\nURL=\n")
    with pytest.raises(SourceError, match="не указан URL"):
        read_url_file(path)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/file",
        "file:///C:/secret.txt",
        "javascript:alert(1)",
    ],
)
def test_read_url_file_rejects_non_http_schemes(tmp_path: Path, url: str) -> None:
    path = write_file(tmp_path / "scheme.url", f"[InternetShortcut]\nURL={url}\n")
    with pytest.raises(SourceError, match=r"http или https"):
        read_url_file(path)


@pytest.mark.parametrize(
    "url",
    [
        "https://",
        "https://example.com/a b",
        "not a url",
    ],
)
def test_read_url_file_rejects_malformed_urls(tmp_path: Path, url: str) -> None:
    path = write_file(tmp_path / "bad.url", f"[InternetShortcut]\nURL={url}\n")
    with pytest.raises(SourceError, match="некорректный URL"):
        read_url_file(path)
