from __future__ import annotations

from pathlib import Path

import pytest

from html2fb2.cli import build_parser, main


def test_parser_accepts_crawl_and_images_flags_with_defaults_false() -> None:
    parser = build_parser()
    args = parser.parse_args(["https://example.com/article"])
    assert args.crawl is False
    assert args.images is False
    assert args.image_hosts is None
    args = parser.parse_args(
        [
            "https://example.com/article",
            "--crawl",
            "--images",
            "--image-host",
            "custom.example",
            "--image-host",
            "second.example",
        ]
    )
    assert args.crawl is True
    assert args.images is True
    assert args.image_hosts == ["custom.example", "second.example"]
    help_text = parser.format_help()
    normalized_help = " ".join(help_text.split())
    assert "--crawl" in help_text
    assert "--images" in help_text
    assert "--image-host" in help_text
    assert "depth 2" in normalized_help
    assert "JPEG/PNG/GIF" in normalized_help
    assert "replaces series book mode" in normalized_help
    assert "even without --crawl" in normalized_help


def test_cli_passes_flags_and_prints_warnings_to_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, object]] = []
    output = tmp_path / "result.fb2"

    def fake_save(
        source,
        output=None,
        *,
        crawl=False,
        images=False,
        image_hosts=None,
        warnings=None,
        **kwargs,
    ):
        calls.append(
            {
                "source": source,
                "output": output,
                "crawl": crawl,
                "images": images,
                "image_hosts": image_hosts,
            }
        )
        if warnings is not None:
            warnings.append("Пропущено изображение: домен cdn.example не разрешён")
        return output_path

    output_path = output
    monkeypatch.setattr("html2fb2.cli.save_fb2", fake_save)

    assert (
        main(
            [
                "https://example.com/article",
                "-o",
                str(output),
                "--crawl",
                "--images",
                "--image-host",
                "custom.example",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert captured.out.strip() == str(output)
    assert "html2fb2: предупреждение:" in captured.err
    assert "cdn.example" in captured.err
    assert calls == [
        {
            "source": "https://example.com/article",
            "output": str(output),
            "crawl": True,
            "images": True,
            "image_hosts": ["custom.example"],
        }
    ]


def test_cli_default_flags_are_false_and_no_warnings_printed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, object]] = []
    output = tmp_path / "result.fb2"

    def fake_save(
        source,
        output=None,
        *,
        crawl=False,
        images=False,
        warnings=None,
        **kwargs,
    ):
        calls.append({"crawl": crawl, "images": images})
        return output

    monkeypatch.setattr("html2fb2.cli.save_fb2", fake_save)
    assert main(["https://example.com/article", "-o", str(output)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert calls == [{"crawl": False, "images": False}]


@pytest.mark.parametrize("bad_host", ["https://evil.example", "*", "evil.example/path"])
def test_cli_rejects_invalid_image_host(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_host: str,
) -> None:
    output = tmp_path / "result.fb2"
    assert (
        main(
            [
                "https://example.com/article",
                "-o",
                str(output),
                "--images",
                "--image-host",
                bad_host,
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "image-host" in captured.err
    assert "Traceback" not in captured.err
    assert not output.exists()


def test_cli_crawl_not_applicable_warning_on_local_html(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "local.html"
    source.write_text(
        "<!DOCTYPE html><html><head><title>Локальная статья</title></head>"
        "<body><article><h1>Локальная статья</h1>"
        "<p>Текст локальной статьи.</p></article></body></html>",
        encoding="utf-8",
    )
    output = tmp_path / "local.fb2"

    assert main([str(source), "-o", str(output), "--crawl"]) == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == str(output)
    assert "html2fb2: предупреждение:" in captured.err
    assert "--crawl неприменим к источнику" in captured.err
    assert "возвращена одиночная статья" in captured.err
    assert output.exists()
    xml = output.read_text(encoding="utf-8")
    assert "Локальная статья" in xml
    assert "Текст локальной статьи." in xml
