#!/usr/bin/env python3
"""Validate an FB2 file against the FB2 2.1 XSD schema and check reference integrity.

Supports both plain .fb2 files and .fb2.zip / .zip archives containing FB2 files.
"""

import sys
import os
from pathlib import Path
from lxml import etree

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from fb2_utils import resolve_fb2_path, cleanup_temp

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK_NS = "http://www.w3.org/1999/xlink"

NSMAP = {"fb": FB2_NS, "xlink": XLINK_NS}

SCHEMA_PATH = os.path.join(SCRIPT_DIR, "..", "references", "fb21.xsd")
XLINK_SCHEMA_PATH = os.path.join(SCRIPT_DIR, "..", "references", "xlink.xsd")


def load_schema():
    """Load the FB2 2.1 XSD schema with xlink support for validation.

    The FB2 schema references xlink:href attributes, which requires the xlink
    namespace schema to be available. We add an explicit xs:import to the FB2
    schema pointing to the bundled xlink.xsd before compiling.
    """
    if not os.path.exists(SCHEMA_PATH):
        print(f"ERROR: Schema file not found: {SCHEMA_PATH}", file=sys.stderr)
        sys.exit(2)

    try:
        # Parse the FB2 schema
        fb2_doc = etree.parse(SCHEMA_PATH)
        fb2_root = fb2_doc.getroot()
        xs_ns = "http://www.w3.org/2001/XMLSchema"

        # Check if xlink.xsd exists and add an import element
        if os.path.exists(XLINK_SCHEMA_PATH):
            # Add xs:import for xlink namespace as the first child
            xlink_import = etree.Element(f"{{{xs_ns}}}import")
            xlink_import.set("namespace", XLINK_NS)
            xlink_import.set("schemaLocation", Path(XLINK_SCHEMA_PATH).resolve().as_uri())
            fb2_root.insert(0, xlink_import)

        schema = etree.XMLSchema(fb2_doc)
        return schema
    except etree.XMLSchemaParseError as e:
        print(f"WARNING: Could not load XSD schema: {e}", file=sys.stderr)
        print("Proceeding with well-formedness and reference checks only.", file=sys.stderr)
        return None


def find_xlink_href(element):
    """Find xlink:href attribute regardless of the prefix used."""
    for attr_name, attr_value in element.attrib.items():
        if attr_name == f"{{{XLINK_NS}}}href" or attr_name.endswith(":href"):
            # Prefer the namespaced version
            pass
    # Direct namespace lookup
    href = element.get(f"{{{XLINK_NS}}}href")
    if href is not None:
        return href
    # Fallback: scan for any :href attribute
    for attr_name, attr_value in element.attrib.items():
        if ":href" in attr_name:
            return attr_value
    return None


def check_references(tree):
    """Check internal reference integrity (ID/href consistency)."""
    root = tree.getroot()
    errors = []

    # Collect all elements with id attributes
    ids = {}  # id -> {"type": element_tag, "body": body_name}
    # Collect all references
    refs = []  # {"href": href, "ref_type": "image"|"a", "type": type_attr, "body": body_name, "line": line}

    def get_body_name(element):
        """Walk up to find the containing body and its name."""
        parent = element.getparent()
        while parent is not None:
            local = etree.QName(parent.tag).localname if "}" in parent.tag else parent.tag
            if local == "body":
                name = parent.get("name")
                return name if name else "main"
            parent = parent.getparent()
        return ""

    # Scan for IDs
    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        id_val = elem.get("id")
        if id_val:
            local_tag = etree.QName(elem.tag).localname if "}" in elem.tag else elem.tag
            ids[f"#{id_val}"] = {
                "type": local_tag,
                "body": get_body_name(elem),
            }

    # Scan for references
    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        local_tag = etree.QName(elem.tag).localname if "}" in elem.tag else elem.tag
        href = find_xlink_href(elem)

        if href is None:
            continue

        if local_tag == "image":
            refs.append({
                "href": href,
                "ref_type": "image",
                "type": "",
                "body": get_body_name(elem),
                "line": elem.sourceline,
            })
        elif local_tag == "a":
            refs.append({
                "href": href,
                "ref_type": "a",
                "type": elem.get("type", ""),
                "body": get_body_name(elem),
                "line": elem.sourceline,
            })

    # Validate references
    for ref in refs:
        href = ref["href"]

        # External links (no # prefix) - just warn for images
        if not href.startswith("#"):
            if ref["ref_type"] == "image":
                errors.append(f"  Line {ref['line']}: External image reference '{href}' (images should be embedded as <binary>)")
            continue

        # Check if target exists
        if href not in ids:
            if ref["type"] == "note":
                errors.append(f"  Line {ref['line']}: Footnote reference to unknown id '{href}'")
            else:
                errors.append(f"  Line {ref['line']}: Reference to unknown id '{href}'")
            continue

        target = ids[href]

        # Image refs must point to binary elements
        if ref["ref_type"] == "image" and target["type"] != "binary":
            errors.append(f"  Line {ref['line']}: Image reference '{href}' points to <{target['type']}>, expected <binary>")

        # Anchor refs must point to sections
        if ref["ref_type"] == "a" and target["type"] != "section":
            errors.append(f"  Line {ref['line']}: Anchor reference '{href}' points to <{target['type']}>, expected <section>")

        # Footnotes must be in notes body
        if ref["ref_type"] == "a" and ref["type"] == "note" and target["body"] != "notes":
            errors.append(f"  Line {ref['line']}: Footnote '{href}' target is in body '{target['body']}', expected body 'notes'")

        # Non-typed anchors should be in the same body
        if ref["ref_type"] == "a" and ref["type"] == "" and ref["body"] != target["body"] and target["body"] != "":
            errors.append(f"  Line {ref['line']}: Non-typed anchor '{href}' crosses body boundary (from '{ref['body']}' to '{target['body']}')")

    return errors


def validate_file(filepath):
    """Validate a single FB2 file. Supports .fb2 and .zip/.fb2.zip archives.

    Returns (is_valid, errors_list).
    """
    errors = []

    # Check file exists
    if not os.path.exists(filepath):
        return False, [f"File not found: {filepath}"]

    # Resolve path (extract from ZIP if needed)
    temp_dir = None
    try:
        actual_path, temp_dir = resolve_fb2_path(filepath)
    except ValueError as e:
        return False, [str(e)]

    # Parse XML
    try:
        tree = etree.parse(actual_path)
    except etree.XMLSyntaxError as e:
        cleanup_temp(temp_dir)
        return False, [f"XML syntax error: {e}"]

    # XSD schema validation
    schema = load_schema()
    if schema is not None:
        if not schema.validate(tree):
            for error in schema.error_log:
                errors.append(f"  Line {error.line}, Col {error.column}: {error.message}")

    # Reference integrity checks
    ref_errors = check_references(tree)
    errors.extend(ref_errors)

    cleanup_temp(temp_dir)
    return len(errors) == 0, errors


def main():
    if len(sys.argv) < 2:
        print("Usage: validate_fb2.py <file.fb2> [file2.fb2 ...]", file=sys.stderr)
        sys.exit(2)

    all_valid = True
    for filepath in sys.argv[1:]:
        print(f"Validating: {filepath}")
        is_valid, errors = validate_file(filepath)

        if is_valid:
            print(f"  VALID")
        else:
            all_valid = False
            print(f"  INVALID ({len(errors)} error(s)):")
            for error in errors:
                print(f"  {error}")
        print()

    sys.exit(0 if all_valid else 1)


if __name__ == "__main__":
    main()
