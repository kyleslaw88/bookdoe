#!/usr/bin/env python3
"""Live check of the metadata chain against Nathan Dylan Goodwin's real data (#863).

Usage: OPENREADS_URL=http://host:8790 OPENREADS_API_KEY=... python scripts/check_goodwin.py

Asserts that one author record carries The Orange Lilies and that Hiding the Past is
position 1 and The Lost Ancestor position 2 of the Forensic Genealogist
series. Exit 0 when all hold; otherwise prints what the providers returned and exits 1.
Hardcover needs HARDCOVER_API_KEY on the openreads service; without it the series checks
are expected to fail and the output records what Open Library alone returns.
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request

BASE = os.environ.get("OPENREADS_URL", "http://localhost:8790").rstrip("/")
KEY = os.environ.get("OPENREADS_API_KEY", "")
AUTHOR = "Nathan Dylan Goodwin"
SERIES = "Forensic Genealogist"
EXPECT = {"hiding the past": "1", "the lost ancestor": "2"}


def get(path, **params):
    req = urllib.request.Request(f"{BASE}/api/v2{path}?{urllib.parse.urlencode(params)}", headers={"X-Api-Key": KEY, "User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def norm(text):
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def main():
    problems, seen = [], {}
    authors = [a for a in get("/contributors", q=AUTHOR)["items"] if norm(a["name"]) == norm(AUTHOR)]
    seen["authors"] = [(a["id"], a["name"]) for a in authors]
    if len(authors) != 1:
        problems.append(f"expected one {AUTHOR} record, got {len(authors)}")
    titles = []
    if authors:
        titles = [w["title"] for w in get(f"/contributors/{authors[0]['id']}/works", refresh="true")["items"]]
    seen["titles"] = titles
    if "the orange lilies" not in {norm(t) for t in titles}:
        problems.append("The Orange Lilies missing from the author page")
    found = [s for s in get("/series", q=SERIES)["items"] if SERIES.lower() in s["name"].lower()]
    seen["series"] = [(s["id"], s["name"], s.get("work_count")) for s in found]
    positions = {}
    for s in found:
        for w in get(f"/series/{s['id']}")["works"]:
            positions.setdefault(norm(w["title"]), w["position"])
    seen["positions"] = positions
    for title, pos in EXPECT.items():
        if str(positions.get(title)) != pos:
            problems.append(f"{title}: position {positions.get(title)!r}, expected {pos}")
    print(json.dumps(seen, indent=2))
    for p in problems:
        print("FAIL:", p)
    print("OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
