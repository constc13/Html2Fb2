from __future__ import annotations

import functools
import importlib.util
import sys
import time
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from lxml import etree

from html2fb2.settings import XLINK_NS

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
XSD_PATH = ROOT / ".opencode" / "skills" / "fb-skill" / "references" / "fb21.xsd"
XLINK_XSD_PATH = XSD_PATH.with_name("xlink.xsd")
SCRIPTS_DIR = ROOT / ".opencode" / "skills" / "fb-skill" / "scripts"

_FB_SCRIPT_DEPENDENCIES = {
    "fb2_utils": (),
    "extract_text": ("fb2_utils",),
    "validate_fb2": ("fb2_utils",),
    "cleanup_fb2": (),
    "reformat_fb2": ("fb2_utils",),
    "compare_text": ("extract_text",),
}


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def parse_fb2(xml: str) -> etree._Element:
    return etree.fromstring(xml.encode("utf-8"))


def normalize_text(text: str) -> str:
    return " ".join(text.split())


@functools.cache
def _xsd_schema() -> etree.XMLSchema:
    fb2_doc = etree.parse(str(XSD_PATH))
    if XLINK_XSD_PATH.exists():
        xs_ns = "http://www.w3.org/2001/XMLSchema"
        xlink_import = etree.Element(f"{{{xs_ns}}}import")
        xlink_import.set("namespace", XLINK_NS)
        xlink_import.set("schemaLocation", XLINK_XSD_PATH.resolve().as_uri())
        fb2_doc.getroot().insert(0, xlink_import)
    return etree.XMLSchema(fb2_doc)


def validate_against_xsd(xml: str) -> None:
    if not XSD_PATH.exists():
        pytest.skip("FB2 XSD schema is not available")
    schema = _xsd_schema()
    root = parse_fb2(xml)
    assert schema.validate(root), "\n".join(str(error) for error in schema.error_log)


def make_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def freezetime(monkeypatch: pytest.MonkeyPatch) -> tuple[list[float], list[float]]:
    clock = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    return sleeps, clock


@functools.cache
def load_fb_script(name: str) -> ModuleType:
    if name not in _FB_SCRIPT_DEPENDENCIES:
        raise ValueError(f"Unknown fb-skill script: {name}")
    for dependency in _FB_SCRIPT_DEPENDENCIES[name]:
        load_fb_script(dependency)
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def review_reference_errors(xml: str) -> list[str]:
    tree = etree.ElementTree(parse_fb2(xml))
    return load_fb_script("validate_fb2").check_references(tree)
