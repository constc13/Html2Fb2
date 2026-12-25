import io
import os
import stat
import unicodedata
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from helpers import load_fb_script

cleanup_fb2 = load_fb_script("cleanup_fb2")
fb2_utils = load_fb_script("fb2_utils")
validate_fb2 = load_fb_script("validate_fb2")
compare_text = load_fb_script("compare_text")
extract_text = load_fb_script("extract_text")

MINIMAL_FB2 = (
    '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
    "<body><section><p>Text.</p></section></body>"
    "</FictionBook>"
).encode("utf-8")


class FailingTree:
    """XML tree stub that writes a partial file and then fails."""

    def write(self, path, **kwargs):
        with open(path, "wb") as f:
            f.write(b"partial")
        raise RuntimeError("write failed")


def _casefold(path):
    return unicodedata.normalize("NFC", str(Path(path))).casefold()


def test_write_atomic_keeps_original_on_error(tmp_path):
    target = tmp_path / "book.fb2"
    original = b"<FictionBook>original</FictionBook>"
    target.write_bytes(original)

    with pytest.raises(RuntimeError):
        cleanup_fb2.write_atomic(FailingTree(), str(target))

    assert target.read_bytes() == original
    assert list(tmp_path.iterdir()) == [target]


def test_extract_fb2_from_zip_same_basename_uses_first(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a/book.fb2", b"first")
        zf.writestr("b/book.fb2", b"second")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [name for _, name in extracted] == ["a/book.fb2", "b/book.fb2"]
    assert [Path(path).name.casefold() for path, _ in extracted] == ["book.fb2", "book_1.fb2"]
    assert len({_casefold(path) for path, _ in extracted}) == 2
    assert Path(extracted[0][0]).read_bytes() == b"first"
    assert Path(extracted[1][0]).read_bytes() == b"second"


def test_extract_fb2_from_zip_nfc_nfd_names_keep_both_contents(tmp_path):
    # _path_key is platform-independent, so the NFD entry always collides with
    # the NFC one and always gets a suffix; keys are unique and no content is lost.
    nfc_name = "caf\u00e9.fb2"
    nfd_name = "cafe\u0301.fb2"
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(nfc_name, b"nfc")
        zf.writestr(nfd_name, b"nfd")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert len(extracted) == 2
    assert len({_casefold(path) for path, _ in extracted}) == 2
    contents = {p.read_bytes() for p in target_dir.iterdir() if p.is_file()}
    assert contents == {b"nfc", b"nfd"}


def test_extract_fb2_from_zip_creates_missing_target_dir(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a/book.fb2", b"data")

    target_dir = tmp_path / "missing" / "out"
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert target_dir.is_dir()
    assert [name for _, name in extracted] == ["a/book.fb2"]
    assert Path(extracted[0][0]).read_bytes() == b"data"


def test_extract_fb2_from_zip_existing_directory_named_like_member(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("book.fb2", b"data")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    blocker = target_dir / "book.fb2"
    blocker.mkdir()
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    # The exact member name is a directory: the pre-scan occupies its key,
    # the FB2 lands in a suffixed name and the directory stays intact.
    assert [Path(path).name for path, _ in extracted] == ["book_1.fb2"]
    assert Path(extracted[0][0]).read_bytes() == b"data"
    assert blocker.is_dir()
    assert not (target_dir / "book.fb2").is_file()


def test_extract_fb2_from_zip_windows_directory_race(monkeypatch, tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("book.fb2", b"data")

    target_dir = tmp_path / "out"
    target_dir.mkdir()

    real_open = open
    state = {"raced": False}

    def racing_open(file, mode="r", *args, **kwargs):
        # Windows raises PermissionError (not FileExistsError/IsADirectoryError)
        # when "xb" hits a directory created after the pre-scan.
        if mode == "xb" and not state["raced"]:
            (target_dir / "book.fb2").mkdir()
            state["raced"] = True
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(fb2_utils, "open", racing_open, raising=False)
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [Path(path).name for path, _ in extracted] == ["book_1.fb2"]
    assert Path(extracted[0][0]).read_bytes() == b"data"
    assert (target_dir / "book.fb2").is_dir()


def test_extract_fb2_from_zip_permission_error_without_directory_propagates(monkeypatch, tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("book.fb2", b"data")

    target_dir = tmp_path / "out"
    target_dir.mkdir()

    def denied_open(file, mode="r", *args, **kwargs):
        if mode == "xb":
            raise PermissionError(13, "Permission denied", str(file))
        return open(file, mode, *args, **kwargs)

    monkeypatch.setattr(fb2_utils, "open", denied_open, raising=False)

    with pytest.raises(PermissionError):
        fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))


def test_extract_fb2_from_zip_case_only_names_get_suffixed(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a/Book.fb2", b"first")
        zf.writestr("b/book.fb2", b"second")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [name for _, name in extracted] == ["a/Book.fb2", "b/book.fb2"]
    assert len({_casefold(path) for path, _ in extracted}) == 2
    assert Path(extracted[0][0]).name == "Book.fb2"
    assert Path(extracted[1][0]).name.casefold() == "book_1.fb2"
    assert Path(extracted[0][0]).read_bytes() == b"first"
    assert Path(extracted[1][0]).read_bytes() == b"second"


def test_extract_fb2_from_zip_keeps_existing_target_file(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a/Book.fb2", b"from zip")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    existing = target_dir / "book.fb2"
    existing.write_bytes(b"user file")

    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [name for _, name in extracted] == ["a/Book.fb2"]
    assert existing.read_bytes() == b"user file"
    assert _casefold(extracted[0][0]) != _casefold(existing)
    assert Path(extracted[0][0]).name.casefold() == "book_1.fb2"
    assert Path(extracted[0][0]).read_bytes() == b"from zip"


def test_extract_fb2_from_zip_suffix_sequence_skips_existing(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a/book.fb2", b"first")
        zf.writestr("b/book.fb2", b"second")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    existing_book = target_dir / "book.fb2"
    existing_book.write_bytes(b"user book")
    existing_suffix = target_dir / "book_1.fb2"
    existing_suffix.write_bytes(b"user book 1")

    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [name for _, name in extracted] == ["a/book.fb2", "b/book.fb2"]
    names = [Path(path).name.casefold() for path, _ in extracted]
    assert names == ["book_2.fb2", "book_3.fb2"]
    assert len({_casefold(path) for path, _ in extracted}) == 2
    assert existing_book.read_bytes() == b"user book"
    assert existing_suffix.read_bytes() == b"user book 1"
    assert Path(extracted[0][0]).read_bytes() == b"first"
    assert Path(extracted[1][0]).read_bytes() == b"second"


def test_extract_fb2_from_zip_drive_path_stays_inside_target(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("D:/coursing/evil.fb2", b"evil")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [name for _, name in extracted] == ["D:/coursing/evil.fb2"]
    extracted_path = Path(extracted[0][0]).resolve()
    extracted_path.relative_to(target_dir.resolve())
    assert extracted_path.read_bytes() == b"evil"
    assert {p.name for p in tmp_path.iterdir()} == {"archive.zip", "out"}


def test_process_file_keeps_original_on_write_error(tmp_path, monkeypatch):
    inp = tmp_path / "book.fb2"
    inp.write_bytes(MINIMAL_FB2)
    original = inp.read_bytes()
    real_write_atomic = cleanup_fb2.write_atomic

    def failing_write_atomic(tree, outpath):
        real_write_atomic(FailingTree(), outpath)

    monkeypatch.setattr(cleanup_fb2, "write_atomic", failing_write_atomic)

    with pytest.raises(RuntimeError):
        cleanup_fb2.process_file(str(inp), str(inp))

    assert inp.read_bytes() == original
    assert list(tmp_path.iterdir()) == [inp]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file mode check")
def test_process_file_result_mode_is_0600_on_posix(tmp_path):
    inp = tmp_path / "book.fb2"
    inp.write_bytes(MINIMAL_FB2)
    target = tmp_path / "out.fb2"

    cleanup_fb2.process_file(str(inp), str(target))

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_check_references_skips_comments():
    xml = (
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" '
        'xmlns:l="http://www.w3.org/1999/xlink">'
        "<body><!-- комментарий -->"
        '<section id="s1"><p>Text</p></section>'
        "</body></FictionBook>"
    )
    tree = etree.parse(io.BytesIO(xml.encode("utf-8")))
    errors = validate_fb2.check_references(tree)
    assert errors == []


def _write_minimal_fb2(tmp_path, name, paragraph):
    path = tmp_path / name
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        f"<body><section><p>{paragraph}</p></section></body>"
        "</FictionBook>",
        encoding="utf-8",
    )
    return path


def test_compare_text_normalizes_middle_dot_placeholder_and_spaces(tmp_path):
    leading = _write_minimal_fb2(tmp_path, "leading.fb2", "  Текст статьи")
    placeholder = _write_minimal_fb2(
        tmp_path,
        "placeholder.fb2",
        "\u00b7\u00b7Текст\u00b7\u00b7статьи",
    )

    is_identical, diff_text, stats = compare_text.compare_files(
        str(leading), str(placeholder)
    )

    assert is_identical is True
    assert diff_text == ""
    assert stats["lines_original"] == stats["lines_modified"] == 1
    assert stats["chars_original"] == stats["chars_modified"]


def test_compare_text_detects_real_text_loss(tmp_path):
    original = _write_minimal_fb2(tmp_path, "original.fb2", "Текст статьи.")
    shortened = _write_minimal_fb2(tmp_path, "shortened.fb2", "Текст.")

    is_identical, diff_text, stats = compare_text.compare_files(
        str(original), str(shortened)
    )

    assert is_identical is False
    assert "-Текст статьи." in diff_text
    assert "+Текст." in diff_text
    assert stats["chars_diff"] < 0


def test_extract_text_keeps_middle_dot_placeholder(tmp_path):
    placeholder = _write_minimal_fb2(
        tmp_path,
        "placeholder.fb2",
        "\u00b7\u00b7Текст\u00b7\u00b7статьи",
    )
    output = io.StringIO()

    extract_text.extract_text(str(placeholder), output)

    assert output.getvalue() == "\u00b7\u00b7Текст\u00b7\u00b7статьи\n"
