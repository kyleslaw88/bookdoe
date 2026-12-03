#!/usr/bin/env python3
"""Report what an epub really contains (#815): spine, rendition flags, text per page, image-only verdict.

Usage: python scripts/epub_inspect.py BOOK.epub   (prints JSON)
"""
import json
import posixpath
import re
import sys
import zipfile
from xml.etree import ElementTree as ET

OPF_NS = "{http://www.idpf.org/2007/opf}"
CONTAINER_NS = "{urn:oasis:names:tc:opendocument:xmlns:container}"
# A page counts as text when it has at least this many letters outside script/style/svg.
MIN_TEXT_CHARS = 20


def _page_text(markup):
    markup = re.sub(r"(?is)<(script|style|svg|head)\b.*?</\1>", " ", markup)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip()


def inspect(path):
    with zipfile.ZipFile(path) as z:
        container = ET.fromstring(z.read("META-INF/container.xml"))
        opf_path = container.find(f".//{CONTAINER_NS}rootfile").get("full-path")
        opf = ET.fromstring(z.read(opf_path))
        base = posixpath.dirname(opf_path)
        manifest = {i.get("id"): i for i in opf.iter(f"{OPF_NS}item")}
        metas = {m.get("property"): (m.text or "").strip() for m in opf.iter(f"{OPF_NS}meta") if m.get("property")}
        pages = []
        for ref in opf.iter(f"{OPF_NS}itemref"):
            item = manifest.get(ref.get("idref"))
            if item is None or "html" not in (item.get("media-type") or ""):
                continue
            name = posixpath.normpath(posixpath.join(base, item.get("href")))
            try:
                markup = z.read(name).decode("utf-8", "replace")
            except KeyError:
                continue
            text = _page_text(markup)
            pages.append({"href": name, "chars": len(text),
                          "images": len(re.findall(r"(?i)<(?:img|image)\b", markup))})
        text_pages = sum(1 for p in pages if p["chars"] >= MIN_TEXT_CHARS)
        image_pages = sum(1 for p in pages if p["images"] and p["chars"] < MIN_TEXT_CHARS)
        return {
            "spine_pages": len(pages),
            "rendition_layout": metas.get("rendition:layout"),
            "text_pages": text_pages,
            "image_only_pages": image_pages,
            "image_only": bool(pages) and text_pages <= len(pages) * 0.05 and image_pages > 0,
            "pages": pages,
        }


if __name__ == "__main__":
    report = inspect(sys.argv[1])
    report["pages"] = report["pages"][:10]
    print(json.dumps(report, indent=2))
