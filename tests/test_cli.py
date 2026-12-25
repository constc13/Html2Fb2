from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree

from html2fb2.cli import main
from html2fb2.convert import FetchError
from html2fb2.settings import FB2_NS

FIXTURE_HTML = (Path(__file__).parent / "fixtures" / "pytex_article.html").read_text(
    encoding="utf-8"
)


def make_url_file(path: Path, url: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[InternetShortcut]\nURL={url}\n", encoding="utf-8")
    return path


def test_cli_version_prints_program_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "html2fb2 0.1.0"
    assert captured.err == ""


def test_cli_url_file_writes_to_default_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    url = "https://pytex.school/blog/agent-ready-repository?utm_source=telegram"
    url_file = make_url_file(tmp_path / "In" / "Подготовка репозитория к агентской разработке.url", url)
    calls: list[str] = []

    def fake_fetch(target: str, *, timeout: float = 30.0, client=None) -> str:
        calls.append(target)
        return FIXTURE_HTML

    monkeypatch.setattr("html2fb2.fetch.fetch_html", fake_fetch)

    assert main([str(url_file)]) == 0

    captured = capsys.readouterr()
    expected_relative = Path("Out") / "Подготовка репозитория к агентской разработке.fb2"
    assert captured.out.strip() == str(expected_relative)
    assert captured.err == ""
    assert calls == [url]
    output = tmp_path / expected_relative
    assert output.exists()
    root = etree.fromstring(output.read_text(encoding="utf-8").encode("utf-8"))
    ns = {"fb": FB2_NS}
    assert root.findtext(".//fb:book-title", namespaces=ns) == (
        "Подготовка репозитория к агентской разработке"
    )
    assert root.findtext(".//fb:src-url", namespaces=ns) == (
        "https://pytex.school/blog/agent-ready-repository"
    )


def test_cli_direct_url_with_explicit_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://pytex.school/blog/agent-ready-repository?utm_source=test"
    calls: list[str] = []

    def fake_fetch(target: str, *, timeout: float = 30.0, client=None) -> str:
        calls.append(target)
        return FIXTURE_HTML

    monkeypatch.setattr("html2fb2.fetch.fetch_html", fake_fetch)
    output = tmp_path / "custom" / "article.fb2"

    assert main([url, "-o", str(output)]) == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == str(output)
    assert captured.err == ""
    assert calls == [url]
    assert output.exists()
    assert "Промпт для установки скиллов" in output.read_text(encoding="utf-8")


def test_cli_direct_url_default_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    def fake_fetch(target: str, *, timeout: float = 30.0, client=None) -> str:
        return FIXTURE_HTML

    monkeypatch.setattr("html2fb2.fetch.fetch_html", fake_fetch)

    assert main(["https://pytex.school/blog/agent-ready-repository?utm_source=test"]) == 0

    captured = capsys.readouterr()
    expected = Path("Out") / "agent-ready-repository.fb2"
    assert captured.out.strip() == str(expected)
    assert (tmp_path / expected).exists()


def test_cli_missing_url_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    assert main([str(tmp_path / "In" / "missing.url")]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "не найден" in captured.err
    assert not (tmp_path / "Out").exists()


def test_cli_non_http_url_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    url_file = make_url_file(tmp_path / "bad.url", "ftp://example.com/article")

    assert main([str(url_file)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "http" in captured.err
    assert not (tmp_path / "Out").exists()


def test_cli_invalid_url_file_missing_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    url_file = tmp_path / "broken.url"
    url_file.write_text("URL=https://example.com\n", encoding="utf-8")

    assert main([str(url_file)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[InternetShortcut]" in captured.err
    assert not (tmp_path / "Out").exists()


def test_cli_invalid_url_port_returns_error_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "Out" / "broken.fb2"

    assert main(["https://example.com:notaport/article", "-o", str(output)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "HTTP(S)-URL" in captured.err
    assert "хостом и портом" in captured.err
    assert "Traceback" not in captured.err
    assert not output.exists()
    assert not output.parent.exists()


def test_cli_invalid_url_keeps_existing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "Out" / "book.fb2"
    output.parent.mkdir()
    output.write_text("old content", encoding="utf-8")

    assert main(["https://xn--/article", "-o", str(output)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "Traceback" not in captured.err
    assert output.read_text(encoding="utf-8") == "old content"
    assert sorted(path.name for path in output.parent.iterdir()) == ["book.fb2"]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:notaport/article",
        "https://xn--/article",
        "https://exa\x00mple.com/article",
    ],
)
def test_cli_invalid_url_file_returns_error_without_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    url: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    url_file = make_url_file(tmp_path / "In" / "bad.url", url)

    assert main([str(url_file)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "некорректный URL" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "Out").exists()


def test_cli_fetch_error_message_and_no_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    url_file = make_url_file(tmp_path / "article.url", "https://example.com/article")

    def fake_fetch(target: str, *, timeout: float = 30.0, client=None) -> str:
        raise FetchError(f"Не удалось загрузить {target}: сервер вернул HTTP 500")

    monkeypatch.setattr("html2fb2.fetch.fetch_html", fake_fetch)

    assert main([str(url_file)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "HTTP 500" in captured.err
    assert not (tmp_path / "Out").exists()


def test_cli_extraction_error_message_and_no_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    url_file = make_url_file(tmp_path / "article.url", "https://example.com/article")
    output = tmp_path / "Out" / "article.fb2"

    def fake_fetch(target: str, *, timeout: float = 30.0, client=None) -> str:
        return "<html><body><nav>Меню</nav><footer>Подвал</footer></body></html>"

    monkeypatch.setattr("html2fb2.fetch.fetch_html", fake_fetch)

    assert main([str(url_file), "-o", str(output)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ошибка" in captured.err
    assert "контент" in captured.err
    assert not output.exists()
    assert not output.parent.exists()
