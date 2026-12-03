"""Fixed-layout epubs (#810, "Dinosaurs Before Dark"): the readers must not apply the reflow overrides.

Both readers (iOS reader.js, web consume.js) carry the same <reader-theme-rules> block; it is evaluated
with node, no browser. A fixed-layout epub like the one from the report is also built here and its OPF
checked for the flag the readers key on.
"""
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
READERS = [ROOT / "ios" / "App" / "Reader" / "reader.js", ROOT / "bookdoe" / "app" / "static" / "consume.js"]
THEME = {"bg": "#fff", "fg": "#111", "link": "#00f"}
OPTS = {"size": "120%", "font": "Georgia", "spacing": 1.6, "pad": 8}
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _fixed_epub(path):
    """A small pre-paginated epub shaped like the report: absolute-positioned page, image chapter title."""
    opf = ('<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="i">'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="i">x</dc:identifier><dc:title>Dinosaurs Before Dark</dc:title>'
           '<meta property="rendition:layout">pre-paginated</meta><meta property="rendition:spread">none</meta></metadata>'
           '<manifest><item id="p1" href="p1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="p1"/></spine></package>')
    page = ('<html xmlns="http://www.w3.org/1999/xhtml"><head><meta name="viewport" content="width=600, height=900"/>'
            '<style>body{width:600px;height:900px;margin:0;position:relative}.t{position:absolute;left:500px;top:860px}</style></head>'
            '<body><p class="t">10</p></body></html>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
                   '<rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("content.opf", opf)
        z.writestr("p1.xhtml", page)


def _run(reader, expr):
    src = reader.read_text()
    block = re.search(r"// <reader-theme-rules>.*?// </reader-theme-rules>", src, re.S)
    assert block, f"helper block markers are missing from {reader.name}"
    out = subprocess.run(["node", "-e", f"{block.group(0)}\nconsole.log(JSON.stringify({expr}))"],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_fixed_layout_epub_declares_pre_paginated(tmp_path):
    p = tmp_path / "dbd.epub"
    _fixed_epub(p)
    with zipfile.ZipFile(p) as z:
        assert "rendition:layout\">pre-paginated" in z.read("content.opf").decode()


@needs_node
@pytest.mark.parametrize("reader", READERS, ids=lambda r: r.name)
def test_fixed_layout_gets_colours_only(reader):
    rules = _run(reader, f"readerThemeRules({json.dumps(THEME)}, {json.dumps({**OPTS, 'fixed': True})})")
    assert set(rules) == {"body", "a, a:visited"}
    assert list(rules["body"]) == ["background"]   # no padding, font or line-height on the page


@needs_node
@pytest.mark.parametrize("reader", READERS, ids=lambda r: r.name)
def test_reflowable_keeps_the_overrides(reader):
    rules = _run(reader, f"readerThemeRules({json.dumps(THEME)}, {json.dumps({**OPTS, 'fixed': False})})")
    assert rules["body"]["padding"] == "0 8px !important"
    assert rules["html"]["font-size"] == "120% !important"
    assert "line-height" in rules["body"]


@needs_node
@pytest.mark.parametrize("reader", READERS, ids=lambda r: r.name)
def test_layout_detection(reader):
    assert _run(reader, "[isFixedLayout({layout:'pre-paginated'}), isFixedLayout({layout:''}), isFixedLayout(undefined)]") == [True, False, False]


@pytest.mark.parametrize("reader", READERS, ids=lambda r: r.name)
def test_reader_wires_detection_into_open(reader):
    src = reader.read_text()
    assert "isFixedLayout(book.packaging" in src and "fixed: fixedLayout" in src


@needs_node
@pytest.mark.parametrize("reader", READERS, ids=lambda r: r.name)
def test_image_pages_fit_the_screen(reader):
    """#815: a scanned (image-only) epub shows each page image fitted inside the screen; fixed layout is untouched."""
    rules = _run(reader, f"readerThemeRules({json.dumps(THEME)}, {json.dumps({**OPTS, 'fixed': False})})")
    img = rules["img, svg, image"]
    assert img["max-width"].startswith("100%") and img["max-height"].startswith("90vh") and "contain" in img["object-fit"]
    fixed = _run(reader, f"readerThemeRules({json.dumps(THEME)}, {json.dumps({**OPTS, 'fixed': True})})")
    assert "img, svg, image" not in fixed


def _ios_page_size(expr):
    src = (ROOT / "ios" / "App" / "Reader" / "reader.js").read_text()
    block = re.search(r"// <reader-page-size>.*?// </reader-page-size>", src, re.S)
    assert block
    out = subprocess.run(["node", "-e", f"{block.group(0)}\nconsole.log(JSON.stringify({expr}))"],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


@needs_node
def test_ios_page_is_sized_in_pixels_from_the_live_window():
    """#828: the iOS web view starts at a zero frame; the page must follow the real window, not a stale '100%'."""
    assert _ios_page_size("pageSize({innerWidth: 390.4, innerHeight: 700.9})") == {"width": 390, "height": 700}
    assert _ios_page_size("pageSize({innerWidth: 390, innerHeight: 700, visualViewport: {width: 380, height: 690}})") == {"width": 380, "height": 690}
    assert _ios_page_size("pageSize({innerWidth: 0, innerHeight: 0})") is None


def test_ios_reader_uses_pixel_size_and_refits_on_resize():
    src = (ROOT / "ios" / "App" / "Reader" / "reader.js").read_text()
    assert "width: size.width, height: size.height" in src
    assert "addEventListener('resize', fitPage)" in src and "rendition.resize(" in src


@needs_node
@pytest.mark.parametrize("reader", READERS, ids=lambda r: r.name)
def test_tall_images_stay_inside_one_page(reader):
    """#845: an image as tall as the column spilled into the next one and trapped paging; it is capped and never split."""
    img = _run(reader, f"readerThemeRules({json.dumps(THEME)}, {json.dumps({**OPTS, 'fixed': False})})")["img, svg, image"]
    assert img["display"] == "block" and img["break-inside"] == "avoid"
    assert int(re.match(r"(\d+)vh", img["max-height"]).group(1)) < 100


@needs_node
def test_ios_resize_only_when_the_size_changes():
    """#845: repeated resize events with the same size must not re-display the page (the image page 'flips' back)."""
    src = (ROOT / "ios" / "App" / "Reader" / "reader.js").read_text()
    m = re.search(r"function sizeChanged.*?\n", src)
    assert m
    out = subprocess.run(["node", "-e", f"{m.group(0)}\nconsole.log(JSON.stringify([sizeChanged(null,{{width:1,height:2}}),"
                          "sizeChanged({width:1,height:2},{width:1,height:2}),sizeChanged({width:1,height:2},{width:1,height:3}),sizeChanged(null,null)]))"],
                         capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(out.stdout) == [True, False, True, False]


@needs_node
def test_ios_fitpage_skips_resize_on_a_repeated_size():
    """#845: fitPage (with #829's pixel sizing) calls rendition.resize once per real size change, not per resize event."""
    src = (ROOT / "ios" / "App" / "Reader" / "reader.js").read_text()
    start = src.index("function pageSize(w)")
    end = src.index("window.addEventListener('resize', fitPage)")
    body = src[start:end]
    script = (
        "let calls = [], rendition = { resize: (w, h) => calls.push([w, h]) }, dbg = () => {};\n"
        "const window = { innerWidth: 390, innerHeight: 700 };\n"
        + body +
        "\nfitPage(); fitPage(); fitPage();\n"
        "window.innerHeight = 600; fitPage(); fitPage();\n"
        "console.log(JSON.stringify(calls));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(out.stdout) == [[390, 700], [390, 600]]
