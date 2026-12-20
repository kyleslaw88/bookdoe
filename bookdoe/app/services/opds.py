"""OPDS 1.2 catalog: navigation and acquisition feeds (#409).

Routes live in main.py under /opds; this module builds the Atom documents and runs
the browse queries (authors, series, tags). Every query is limited to works the
viewer may see (tagging.kids_visibility) that have at least one present file, the
same filter the publication feeds use, so a category never links to an empty feed.

XML is serialized by ElementTree, which escapes all text and attributes. Namespaces
are written as plain xmlns attributes: ET.register_namespace is process-global.
"""
from __future__ import annotations

import datetime
from typing import Any
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from .. import db
from . import tagging

ATOM_NS = "http://www.w3.org/2005/Atom"
DC_NS = "http://purl.org/dc/terms/"
OPDS_NS = "http://opds-spec.org/2010/catalog"
OPENSEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"
THR_NS = "http://purl.org/syndication/thread/1.0"
NAV_TYPE = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition"
OPENSEARCH_TYPE = "application/opensearchdescription+xml"
REL_ACQUISITION = "http://opds-spec.org/acquisition"
REL_IMAGE = "http://opds-spec.org/image"
REL_THUMBNAIL = "http://opds-spec.org/image/thumbnail"

# Present-file filter shared by every OPDS query (works aliased as w).
HAS_FILE = (
    "EXISTS (SELECT 1 FROM media_assets ma JOIN media_files mf ON mf.asset_id=ma.id "
    "WHERE ma.work_id=w.id AND mf.missing=0)"
)
# Same, restricted to one media kind (the bound parameter).
KIND_HAS_FILE = (
    "EXISTS (SELECT 1 FROM media_assets mk JOIN media_files mkf ON mkf.asset_id=mk.id "
    "WHERE mk.work_id=w.id AND mk.kind=? AND mkf.missing=0)"
)


def visible(user: dict[str, Any] | None) -> tuple[str, tuple[Any, ...]]:
    """(SQL, params): works this viewer may see that have something to download."""
    clause, params = tagging.kids_visibility(user)
    return f"{clause} AND {HAS_FILE}", params


def timestamp(epoch: float | None) -> str:
    if epoch is None:
        dt = datetime.datetime.now(datetime.timezone.utc)
    else:
        dt = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def href(base: str, path: str, **query: Any) -> str:
    q = {k: v for k, v in query.items() if v is not None}
    return base + path + ("?" + urlencode(q) if q else "")


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = text
    return el


def feed(*, feed_id: str, title: str, updated: str, links: list[dict[str, str]], entries: list[ET.Element],
         total: int | None = None, offset: int = 0, limit: int | None = None) -> bytes:
    root = ET.Element("feed", {"xmlns": ATOM_NS, "xmlns:dc": DC_NS, "xmlns:opds": OPDS_NS,
                               "xmlns:opensearch": OPENSEARCH_NS, "xmlns:thr": THR_NS})
    _sub(root, "id", feed_id)
    _sub(root, "title", title)
    _sub(root, "updated", updated)
    for link in links:
        _sub(root, "link", **link)
    if total is not None:
        _sub(root, "opensearch:totalResults", str(total))
        _sub(root, "opensearch:startIndex", str(offset + 1))
        if limit is not None:
            _sub(root, "opensearch:itemsPerPage", str(limit))
    root.extend(entries)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def page_links(base: str, path: str, feed_type: str, *, limit: int, offset: int, next_offset: int | None,
               **query: Any) -> list[dict[str, str]]:
    """self/start/search plus next and previous when the page has neighbours."""
    links = [
        {"rel": "self", "href": href(base, path, **query, limit=limit, offset=offset or None), "type": feed_type},
        {"rel": "start", "href": base + "/opds", "type": NAV_TYPE},
        {"rel": "search", "href": base + "/opds/search.xml", "type": OPENSEARCH_TYPE},
    ]
    if next_offset is not None:
        links.append({"rel": "next", "href": href(base, path, **query, limit=limit, offset=next_offset), "type": feed_type})
    if offset > 0:
        links.append({"rel": "previous", "href": href(base, path, **query, limit=limit, offset=max(0, offset - limit) or None), "type": feed_type})
    return links


def nav_entry(*, entry_id: str, title: str, link: str, link_type: str, updated: str, content: str | None = None,
              count: int | None = None) -> ET.Element:
    entry = ET.Element("entry")
    _sub(entry, "title", title)
    _sub(entry, "id", entry_id)
    _sub(entry, "updated", updated)
    if content:
        _sub(entry, "content", content, type="text")
    attrs = {"rel": "subsection", "href": link, "type": link_type}
    if count is not None:
        attrs["thr:count"] = str(count)
    _sub(entry, "link", **attrs)
    return entry


def publication_entry(pub: dict[str, Any]) -> ET.Element:
    """One acquisition entry from an _opds_publications item."""
    md = pub["metadata"]
    entry = ET.Element("entry")
    _sub(entry, "title", str(md["title"]))
    _sub(entry, "id", "urn:uuid:" + str(md["identifier"]))
    _sub(entry, "updated", str(md.get("modified") or timestamp(None)))
    for a in md.get("author", []):
        _sub(_sub(entry, "author"), "name", str(a["name"]))
    if md.get("language"):
        _sub(entry, "dc:language", str(md["language"]))
    if md.get("published"):
        _sub(entry, "dc:issued", str(md["published"]))
    for s in md.get("subject", []):
        _sub(entry, "category", term=str(s), label=str(s))
    if md.get("description"):
        _sub(entry, "summary", str(md["description"]), type="text")
    for img in pub.get("images", []):
        _sub(entry, "link", rel=REL_IMAGE, href=str(img["href"]), type=str(img["type"]))
        _sub(entry, "link", rel=REL_THUMBNAIL, href=str(img["href"]), type=str(img["type"]))
    for a in pub.get("links", []):
        attrs = {"rel": REL_ACQUISITION, "href": str(a["href"]), "type": str(a["type"])}
        if a.get("title"):
            attrs["title"] = str(a["title"])
        _sub(entry, "link", **attrs)
    return entry


def opensearch_description(base: str, name: str) -> bytes:
    root = ET.Element("OpenSearchDescription", {"xmlns": OPENSEARCH_NS})
    _sub(root, "ShortName", name[:16])
    _sub(root, "Description", f"Search {name} by title, author or description")
    _sub(root, "InputEncoding", "UTF-8")
    _sub(root, "OutputEncoding", "UTF-8")
    _sub(root, "Url", type=ACQ_TYPE, template=base + "/opds/search?q={searchTerms}")
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


# The browse facets. Each groups visible works by one entity; sort and label come from
# fixed SQL here, never from the request.
_FACETS = {
    "author": (
        "SELECT c.id, c.name, COUNT(DISTINCT w.id) n, MAX(w.updated_at) u FROM contributors c "
        "JOIN work_contributors wc ON wc.contributor_id=c.id AND wc.role='author' "
        "JOIN works w ON w.id=wc.work_id WHERE {visible} "
        "GROUP BY c.id ORDER BY COALESCE(c.sort_name,c.name) COLLATE NOCASE, c.id",
        "SELECT COUNT(DISTINCT wc.contributor_id) n FROM work_contributors wc "
        "JOIN works w ON w.id=wc.work_id WHERE wc.role='author' AND {visible}",
    ),
    "series": (
        "SELECT s.id, s.name, COUNT(DISTINCT w.id) n, MAX(w.updated_at) u FROM series s "
        "JOIN series_memberships sm ON sm.series_id=s.id "
        "JOIN works w ON w.id=sm.work_id WHERE {visible} "
        "GROUP BY s.id ORDER BY COALESCE(s.sort_name,s.name) COLLATE NOCASE, s.id",
        "SELECT COUNT(DISTINCT sm.series_id) n FROM series_memberships sm "
        "JOIN works w ON w.id=sm.work_id WHERE {visible}",
    ),
    "tag": (
        "SELECT t.id, t.name, COUNT(DISTINCT w.id) n, MAX(w.updated_at) u FROM tags t "
        "JOIN work_tags wt ON wt.tag_id=t.id "
        "JOIN works w ON w.id=wt.work_id WHERE {visible} "
        "GROUP BY t.id ORDER BY t.name COLLATE NOCASE, t.id",
        "SELECT COUNT(DISTINCT wt.tag_id) n FROM work_tags wt "
        "JOIN works w ON w.id=wt.work_id WHERE {visible}",
    ),
}
FACETS = tuple(_FACETS)


def browse(facet: str, user: dict[str, Any] | None, *, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    """(rows of id/name/n/u, total) for one facet page."""
    rows_sql, count_sql = _FACETS[facet]
    clause, params = visible(user)
    total = db.one(count_sql.format(visible=clause), params)["n"]  # nosec B608
    rows = db.all(rows_sql.format(visible=clause) + " LIMIT ? OFFSET ?", (*params, limit, offset))  # nosec B608
    return rows, total


def library_counts(user: dict[str, Any] | None) -> dict[str, int]:
    """Visible works with a present file, overall and per media kind."""
    clause, params = visible(user)
    out = {"all": db.one(f"SELECT COUNT(*) n FROM works w WHERE {clause}", params)["n"]}  # nosec B608
    for kind in ("ebook", "audiobook"):
        out[kind] = db.one(
            f"SELECT COUNT(*) n FROM works w WHERE {clause} AND {KIND_HAS_FILE}",  # nosec B608
            (*params, kind),
        )["n"]
    return out

