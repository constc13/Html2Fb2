#!/usr/bin/env python3
"""Shared utilities for FB2 scripts: ZIP extraction, file handling."""

import os
import sys
import zipfile
import tempfile


def find_fb2_in_zip(zip_path):
    """Find .fb2 files inside a ZIP archive. Returns list of names."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        return [n for n in zf.namelist() if n.lower().endswith(".fb2")]


def extract_fb2_from_zip(zip_path, target_dir=None):
    """Extract .fb2 files from a ZIP archive.

    Returns a list of (extracted_path, original_name_in_zip) tuples.
    If target_dir is None, uses a temporary directory.
    """
    if target_dir is None:
        target_dir = tempfile.mkdtemp(prefix="fb2_")

    fb2_names = find_fb2_in_zip(zip_path)
    if not fb2_names:
        return []

    extracted = []
    used_paths = set()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for name in fb2_names:
            # Use only the final component and sanitize it to keep paths inside
            # target_dir even for members containing a drive letter.
            filename = name.replace("\\", "/").rsplit("/", 1)[-1]
            filename = filename.replace(":", "_").strip()
            if filename in ("", ".", ".."):
                filename = "book.fb2"
            out_path = os.path.join(target_dir, filename)
            base, ext = os.path.splitext(out_path)
            n = 1
            # Key occupancy case-insensitively (Windows treats Book.fb2 and
            # book.fb2 as the same file) while keeping original names in output.
            while os.path.normcase(out_path) in used_paths:
                out_path = f"{base}_{n}{ext}"
                n += 1
            used_paths.add(os.path.normcase(out_path))
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with zf.open(name) as src, open(out_path, "wb") as dst:
                dst.write(src.read())
            extracted.append((out_path, name))

    return extracted


def is_zip_file(filepath):
    """Check if a file is a ZIP archive (by magic bytes or extension)."""
    if filepath.lower().endswith(".zip") or filepath.lower().endswith(".fb2.zip"):
        return True
    try:
        with open(filepath, "rb") as f:
            magic = f.read(4)
            return magic[:2] == b"PK"
    except (IOError, OSError):
        return False


def cleanup_temp(temp_dir):
    """Clean up a temporary directory if it's not None."""
    if temp_dir:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)


def resolve_fb2_path(filepath):
    """Resolve an FB2 file path, extracting from ZIP if needed.

    Returns (actual_fb2_path, temp_dir_to_cleanup).
    Caller is responsible for cleaning up temp_dir.
    """
    if is_zip_file(filepath):
        temp_dir = tempfile.mkdtemp(prefix="fb2_")
        extracted = extract_fb2_from_zip(filepath, temp_dir)
        if not extracted:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise ValueError(f"No .fb2 files found in ZIP archive: {filepath}")
        if len(extracted) > 1:
            names = [name for _, name in extracted]
            print(f"WARNING: ZIP contains multiple FB2 files: {names}", file=sys.stderr)
            print(f"Using first: {names[0]}", file=sys.stderr)
        return extracted[0][0], temp_dir
    return filepath, None
