#!/usr/bin/env python3
"""Compare text content of two FB2 files to detect text loss or unintended changes.

Extracts pure text from both files and shows a unified diff.
Exit code: 0 if identical, 1 if different, 2 on error.
"""

import sys
import os
import io
import difflib

# Import extract_text from sibling module
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from extract_text import extract_text


def compare_files(file1, file2):
    """Compare text content of two FB2 files. Returns (is_identical, diff_text, stats)."""
    # Extract text from both files
    buf1 = io.StringIO()
    buf2 = io.StringIO()

    extract_text(file1, buf1)
    extract_text(file2, buf2)

    lines1 = buf1.getvalue().splitlines(keepends=True)
    lines2 = buf2.getvalue().splitlines(keepends=True)

    # Compute diff
    diff = list(difflib.unified_diff(
        lines1, lines2,
        fromfile=os.path.basename(file1),
        tofile=os.path.basename(file2),
        lineterm="\n",
    ))

    # Compute stats
    added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))

    # Character-level stats
    text1 = buf1.getvalue()
    text2 = buf2.getvalue()
    char_diff = len(text2) - len(text1)

    stats = {
        "lines_original": len(lines1),
        "lines_modified": len(lines2),
        "lines_added": added,
        "lines_removed": removed,
        "chars_original": len(text1),
        "chars_modified": len(text2),
        "chars_diff": char_diff,
    }

    is_identical = len(diff) == 0
    diff_text = "".join(diff)

    return is_identical, diff_text, stats


def main():
    if len(sys.argv) < 3:
        print("Usage: compare_text.py <original.fb2> <modified.fb2>", file=sys.stderr)
        sys.exit(2)

    file1 = sys.argv[1]
    file2 = sys.argv[2]

    for f in [file1, file2]:
        if not os.path.exists(f):
            print(f"ERROR: File not found: {f}", file=sys.stderr)
            sys.exit(2)

    is_identical, diff_text, stats = compare_files(file1, file2)

    if is_identical:
        print("TEXT IDENTICAL")
        print(f"  Lines: {stats['lines_original']}")
        print(f"  Characters: {stats['chars_original']}")
        sys.exit(0)
    else:
        print("TEXT DIFFERS")
        print(f"  Original: {stats['lines_original']} lines, {stats['chars_original']} chars")
        print(f"  Modified: {stats['lines_modified']} lines, {stats['chars_modified']} chars")
        print(f"  Lines added: {stats['lines_added']}, removed: {stats['lines_removed']}")
        print(f"  Character difference: {stats['chars_diff']:+d}")
        print()
        print("--- Diff ---")
        print(diff_text)
        sys.exit(1)


if __name__ == "__main__":
    main()
