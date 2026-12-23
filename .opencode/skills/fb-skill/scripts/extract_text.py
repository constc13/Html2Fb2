#!/usr/bin/env python3
"""Extract pure text content from an FB2 file, preserving reading order.

Outputs one logical text block per line (paragraph, verse line, title, subtitle, etc.).
Used for before/after comparison to detect text loss.

Supports both plain .fb2 files and .fb2.zip / .zip archives containing FB2 files.
"""

import sys
import os
from lxml import etree

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from fb2_utils import resolve_fb2_path, cleanup_temp

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"

# Elements whose text content should be extracted as separate lines
TEXT_ELEMENTS = {
    f"{{{FB2_NS}}}p",
    f"{{{FB2_NS}}}v",
    f"{{{FB2_NS}}}subtitle",
    f"{{{FB2_NS}}}text-author",
    f"{{{FB2_NS}}}th",
    f"{{{FB2_NS}}}td",
}

# Elements that produce a blank line separator
SEPARATOR_ELEMENTS = {
    f"{{{FB2_NS}}}empty-line",
}

# Elements to skip entirely (binary data, stylesheets)
SKIP_ELEMENTS = {
    f"{{{FB2_NS}}}binary",
    f"{{{FB2_NS}}}stylesheet",
}

# Title elements -- extract but mark as titles for context
TITLE_ELEMENTS = {
    f"{{{FB2_NS}}}title",
}


def extract_text_from_element(element):
    """Recursively extract all text from an element, including tail text of children."""
    parts = []
    if element.text:
        parts.append(element.text)
    for child in element:
        # Skip binary and stylesheet content
        if child.tag in SKIP_ELEMENTS:
            if child.tail:
                parts.append(child.tail)
            continue
        parts.extend(extract_text_from_element(child))
        if child.tail:
            parts.append(child.tail)
    return parts


def get_element_text(element):
    """Get the full text content of an element as a single string."""
    parts = extract_text_from_element(element)
    text = "".join(parts).strip()
    # Normalize internal whitespace
    return " ".join(text.split())


def extract_text(filepath, output=sys.stdout):
    """Extract all text content from an FB2 file. Supports .fb2 and .zip/.fb2.zip."""
    if not os.path.exists(filepath):
        print(f"ERROR: File not found: {filepath}", file=sys.stderr)
        sys.exit(2)

    temp_dir = None
    try:
        actual_path, temp_dir = resolve_fb2_path(filepath)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)

    try:
        tree = etree.parse(actual_path)
    except etree.XMLSyntaxError as e:
        cleanup_temp(temp_dir)
        print(f"ERROR: XML syntax error: {e}", file=sys.stderr)
        sys.exit(2)

    root = tree.getroot()

    def walk(element):
        """Walk the tree and yield text lines."""
        if element.tag in SKIP_ELEMENTS:
            return

        if element.tag in SEPARATOR_ELEMENTS:
            yield ""
            return

        if element.tag in TEXT_ELEMENTS:
            text = get_element_text(element)
            if text:
                yield text
            return

        # For title elements, extract each <p> child separately
        if element.tag in TITLE_ELEMENTS:
            for child in element:
                if child.tag == f"{{{FB2_NS}}}p":
                    text = get_element_text(child)
                    if text:
                        yield text
            return

        # For container elements, recurse into children
        for child in element:
            yield from walk(child)

    # Walk the entire document starting from body elements
    for body in root.iter(f"{{{FB2_NS}}}body"):
        body_name = body.get("name", "")
        if body_name:
            output.write(f"[body: {body_name}]\n")
        for line in walk(body):
            output.write(line + "\n")

    cleanup_temp(temp_dir)


def main():
    if len(sys.argv) < 2:
        print("Usage: extract_text.py <file.fb2> [--output file.txt]", file=sys.stderr)
        sys.exit(2)

    filepath = sys.argv[1]
    output = sys.stdout

    if "--output" in sys.argv:
        idx = sys.argv.index("--output")
        if idx + 1 < len(sys.argv):
            output = open(sys.argv[idx + 1], "w", encoding="utf-8")

    extract_text(filepath, output)

    if output is not sys.stdout:
        output.close()


if __name__ == "__main__":
    main()
