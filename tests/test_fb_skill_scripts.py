import io
import os
import stat
import sys
import zipfile
from pathlib import Path

import pytest
from lxml import etree

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / ".opencode" / "skills" / "fb-skill" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import cleanup_fb2  # noqa: E402
import fb2_utils  # noqa: E402
import validate_fb2  # noqa: E402


def test_write_atomic_keeps_original_on_error(tmp_path):
    target = tmp_path / "book.fb2"
    original = b"<FictionBook>original</FictionBook>"
    target.write_bytes(original)

    class FailingTree:
        def write(self, path, **kwargs):
            with open(path, "wb") as f:
                f.write(b"partial")
            raise RuntimeError("write failed")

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
    assert len({path for path, _ in extracted}) == 2
    assert Path(extracted[0][0]).read_bytes() == b"first"
    assert Path(extracted[1][0]).read_bytes() == b"second"


def test_extract_fb2_from_zip_case_only_names_stay_distinct(tmp_path):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a/Book.fb2", b"first")
        zf.writestr("b/book.fb2", b"second")

    target_dir = tmp_path / "out"
    target_dir.mkdir()
    extracted = fb2_utils.extract_fb2_from_zip(str(zip_path), str(target_dir))

    assert [name for _, name in extracted] == ["a/Book.fb2", "b/book.fb2"]
    assert len({path for path, _ in extracted}) == 2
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


MINIMAL_FB2 = (
    '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
    "<body><section><p>Text.</p></section></body>"
    "</FictionBook>"
).encode("utf-8")


def test_process_file_keeps_original_on_write_error(tmp_path, monkeypatch):
    inp = tmp_path / "book.fb2"
    inp.write_bytes(MINIMAL_FB2)
    original = inp.read_bytes()
    real_write_atomic = cleanup_fb2.write_atomic

    class FailingTree:
        def write(self, path, **kwargs):
            with open(path, "wb") as f:
                f.write(b"partial")
            raise RuntimeError("write failed")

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
