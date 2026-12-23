#!/usr/bin/env python3
"""Reformat an FB2 file with consistent indentation and UTF-8 encoding.

Preserves all text content exactly. Binary elements are kept on a single line.
Supports both plain .fb2 files and .fb2.zip / .zip archives containing FB2 files.
"""

import sys
import os
import re
import copy
from lxml import etree

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from fb2_utils import resolve_fb2_path, cleanup_temp

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK_NS = "http://www.w3.org/1999/xlink"

# Elements that contain significant mixed content -- don't add whitespace inside them
MIXED_CONTENT_ELEMENTS = {
    f"{{{FB2_NS}}}p",
    f"{{{FB2_NS}}}v",
    f"{{{FB2_NS}}}subtitle",
    f"{{{FB2_NS}}}text-author",
    f"{{{FB2_NS}}}th",
    f"{{{FB2_NS}}}td",
    f"{{{FB2_NS}}}strong",
    f"{{{FB2_NS}}}emphasis",
    f"{{{FB2_NS}}}strikethrough",
    f"{{{FB2_NS}}}sub",
    f"{{{FB2_NS}}}sup",
    f"{{{FB2_NS}}}code",
    f"{{{FB2_NS}}}style",
    f"{{{FB2_NS}}}a",
}

# Elements whose content should be left on one line (base64 data)
SINGLE_LINE_ELEMENTS = {
    f"{{{FB2_NS}}}binary",
}


def is_mixed_content(element):
    """Check if element is a mixed-content element (text + child elements)."""
    return element.tag in MIXED_CONTENT_ELEMENTS


def indent_tree(element, level=0, indent="  "):
    """Add indentation to XML tree, respecting mixed content elements."""
    if element.tag in SINGLE_LINE_ELEMENTS:
        # Keep binary content on one line, just ensure no extra whitespace
        if element.text:
            element.text = element.text.strip()
        element.tail = "\n" + indent * level
        return

    if is_mixed_content(element):
        # Don't modify whitespace inside mixed content elements
        if level > 0:
            element.tail = "\n" + indent * level
        return

    children = list(element)
    if children:
        # Add newline after opening tag
        if element.text is None or element.text.strip() == "":
            element.text = "\n" + indent * (level + 1)
        # Indent children
        for i, child in enumerate(children):
            indent_tree(child, level + 1, indent)
            # Set tail of last child to close at parent's indent level
            if i == len(children) - 1:
                if child.tail is None or child.tail.strip() == "":
                    child.tail = "\n" + indent * level
            else:
                if not is_mixed_content(child) and child.tag not in SINGLE_LINE_ELEMENTS:
                    if child.tail is None or child.tail.strip() == "":
                        child.tail = "\n" + indent * (level + 1)
    else:
        # Leaf element with no children
        pass

    # Set own tail for siblings
    if level > 0:
        if element.tail is None or element.tail.strip() == "":
            element.tail = "\n" + indent * (level - 1)


def reformat(input_path, output_path=None):
    """Reformat an FB2 file. Supports .fb2 and .zip/.fb2.zip."""
    if not os.path.exists(input_path):
        print(f"ERROR: File not found: {input_path}", file=sys.stderr)
        sys.exit(2)

    temp_dir = None
    try:
        actual_path, temp_dir = resolve_fb2_path(input_path)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)

    try:
        parser = etree.XMLParser(remove_blank_text=False)
        tree = etree.parse(actual_path, parser)
    except etree.XMLSyntaxError as e:
        cleanup_temp(temp_dir)
        print(f"ERROR: XML syntax error: {e}", file=sys.stderr)
        sys.exit(2)

    root = tree.getroot()

    # Apply indentation
    indent_tree(root)

    # Serialize with UTF-8 encoding
    xml_bytes = etree.tostring(
        root,
        xml_declaration=True,
        encoding="utf-8",
        pretty_print=False,  # We handle indentation ourselves
    )

    if output_path:
        with open(output_path, "wb") as f:
            f.write(xml_bytes)
        print(f"Reformatted: {input_path} -> {output_path}")
    else:
        sys.stdout.buffer.write(xml_bytes)
        sys.stdout.buffer.write(b"\n")

    cleanup_temp(temp_dir)


def main():
    if len(sys.argv) < 2:
        print("Usage: reformat_fb2.py <input.fb2> [-o output.fb2]", file=sys.stderr)
        print("       Without -o, writes to stdout.", file=sys.stderr)
        sys.exit(2)

    input_path = sys.argv[1]
    output_path = None

    if "-o" in sys.argv:
        idx = sys.argv.index("-o")
        if idx + 1 < len(sys.argv):
            output_path = sys.argv[idx + 1]
        else:
            print("ERROR: -o requires an output path", file=sys.stderr)
            sys.exit(2)

    reformat(input_path, output_path)


if __name__ == "__main__":
    main()
