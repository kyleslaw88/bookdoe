"""Whisper sync renderer placement on the web (static/player.js, static/consume.js), run with node."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

def _consume(expr: str):
    src = (STATIC / "consume.js").read_text()
    names = []
    for fn in ("needsPlacing", "pdfPageForPercent"):
        m = re.search(rf"export function {fn}\(.*?\n}}\n", src, re.S)
        assert m, fn
        names.append(m.group(0).replace("export ", ""))
    out = subprocess.run(["node", "-e", "\n".join(names) + f"\nconsole.log(JSON.stringify({expr}))"], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_percent_without_location_is_placed_by_the_renderer():
    assert _consume("[needsPlacing({percent: 0.4, location: null}), needsPlacing({percent: 0.4, location: 'epubcfi(/6/2)'}), needsPlacing(null), needsPlacing({percent: 0})]") == [True, False, False, False]


def test_pdf_page_from_percent():
    assert _consume("[pdfPageForPercent(0.5, 200), pdfPageForPercent(0, 200), pdfPageForPercent(1, 200), pdfPageForPercent(0.5, null)]") == [100, 1, 200, None]


def test_ios_app_places_a_percent_only_ebook_position():
    root = Path(__file__).resolve().parents[2] / "ios" / "App"
    assert "startPercent" in (root / "Views" / "EbookReaderView.swift").read_text()
    assert "cfiFromPercentage" in (root / "Reader" / "reader.js").read_text()
