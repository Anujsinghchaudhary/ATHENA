"""Brand SVGs: the helmeted Athena mark and the ATHENA wordmark are safe, self-contained static images."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[2] / "src" / "athena" / "ui" / "assets"
SVG_NS = "{http://www.w3.org/2000/svg}"
FILES = ("mark.svg", "logo.svg")
FORBIDDEN_TAGS = {"script", "foreignObject", "image", "animate", "animateMotion", "animateTransform", "set"}
OLD_OWL_COLORS = ("#6370EE", "#F4C254")
MAX_BYTES = 12 * 1024


def _text(name: str) -> str:
    return (ASSETS / name).read_text(encoding="utf-8")


def _root(name: str) -> ET.Element:
    return ET.fromstring(_text(name))


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _viewbox(name: str) -> tuple[float, ...]:
    return tuple(float(v) for v in _root(name).get("viewBox", "").split())


def _ids(name: str) -> set[str]:
    return {el.get("id") for el in _root(name).iter() if el.get("id")}


@pytest.mark.parametrize("name", FILES)
def test_root_is_an_accessible_svg(name):
    root = _root(name)
    assert root.tag == f"{SVG_NS}svg"
    assert root.get("role") == "img"
    assert root.get("aria-label") == "ATHENA"


def test_mark_is_square_32_and_logo_is_wide():
    assert _viewbox("mark.svg") == (0, 0, 32, 32)
    _, _, width, height = _viewbox("logo.svg")
    assert height == 32 and width > height


@pytest.mark.parametrize("name", FILES)
def test_no_active_content_or_external_references(name):
    for el in _root(name).iter():
        assert _local(el.tag) not in FORBIDDEN_TAGS
        for attr, value in el.attrib.items():
            assert not _local(attr).lower().startswith("on"), attr
            if _local(attr) == "href":
                assert value.startswith("#"), value
            for ref in re.findall(r"url\(([^)]*)\)", value):
                assert ref.strip("'\" ").startswith("#"), ref


def test_mark_needs_no_fonts_and_logo_spells_athena():
    assert not any(_local(el.tag) == "text" for el in _root("mark.svg").iter())
    texts = ["".join(el.itertext()).strip() for el in _root("logo.svg").iter() if _local(el.tag) == "text"]
    assert "ATHENA" in texts


@pytest.mark.parametrize("name", FILES)
def test_old_owl_design_is_gone(name):
    svg = _text(name).upper()
    for color in OLD_OWL_COLORS:
        assert color not in svg


def test_ids_do_not_collide_between_mark_and_logo():
    assert not _ids("mark.svg") & _ids("logo.svg")


@pytest.mark.parametrize("name", FILES)
def test_files_are_small(name):
    assert (ASSETS / name).stat().st_size < MAX_BYTES
