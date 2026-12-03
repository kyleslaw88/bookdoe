"""#815: the epub inspector tells image-only (scanned) books from real text books."""
import importlib.util
import zipfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("epub_inspect", Path(__file__).resolve().parents[1] / "scripts" / "epub_inspect.py")
epub_inspect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(epub_inspect)

CONTAINER = ('<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
             '<rootfile full-path="OEBPS/c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')


def _epub(path, pages, layout=None):
    meta = f'<meta property="rendition:layout">{layout}</meta>' if layout else ""
    items = "".join(f'<item id="p{i}" href="p{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(pages)))
    refs = "".join(f'<itemref idref="p{i}"/>' for i in range(len(pages)))
    opf = (f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata>{meta}</metadata>'
           f'<manifest>{items}</manifest><spine>{refs}</spine></package>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("OEBPS/c.opf", opf)
        for i, body in enumerate(pages):
            z.writestr(f"OEBPS/p{i}.xhtml", f"<html><head><title>t</title></head><body>{body}</body></html>")


def test_image_only_book(tmp_path):
    p = tmp_path / "scan.epub"
    _epub(p, [f'<img src="i{i}.jpg"/>' for i in range(5)], layout="pre-paginated")
    r = epub_inspect.inspect(p)
    assert r["image_only"] and r["image_only_pages"] == 5 and r["text_pages"] == 0
    assert r["rendition_layout"] == "pre-paginated"


def test_text_book(tmp_path):
    p = tmp_path / "text.epub"
    _epub(p, ["<p>" + "A real paragraph of prose. " * 10 + "</p>"] * 3)
    r = epub_inspect.inspect(p)
    assert not r["image_only"] and r["text_pages"] == 3
