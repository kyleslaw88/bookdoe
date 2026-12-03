"""Author and series pages built from the metadata provider, annotated by the library.

The provider decides what exists (an author's whole bibliography, a series' order); the
library only marks each book owned, requested or missing and each author or series
monitored or not. A book, author or series the library has never seen is still listed.
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from typing import Any

from .. import db
from . import authormerge, metadata


class NotFound(Exception):
    pass


_HONORIFICS = {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "professor", "sir", "dame", "lord", "lady", "rev", "fr", "hon"}


def norm_name(name: str | None) -> str:
    """'Mr Nathan Dylan Goodwin' and 'NATHAN DYLAN GOODWIN' give the same key (mirrors
    openreads/aliases.normalize_name)."""
    text = "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c)).lower()
    words = [w for w in re.split(r"[^a-z0-9]+", text) if w]
    while words and words[0] in _HONORIFICS:
        words.pop(0)
    return " ".join(words)


def _title_key(title: str | None) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)|:.*$", "", (title or "").lower())))


_NOISE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_LEAD = re.compile(r"^(the|a|an)\s+")


def _alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.casefold())


def title_keys(title: str | None, series_names: list[str] | None = None) -> set[str]:
    """Normalized forms of a title that count as the same book: case, punctuation, a leading article,
    a bracketed series note, a subtitle, and a leading series name or 'Book 3:' prefix are all ignored."""
    t = _NOISE.sub(" ", unicodedata.normalize("NFKD", title or "")).strip()
    for name in series_names or []:
        if name and t.casefold().startswith(name.casefold()):
            rest = re.sub(r"^[\s,:#\-–—]*(book\s*)?\d*[\s,:#\-–—]*", "", t[len(name):], flags=re.I).strip()
            if rest:
                t = rest
    parts = [t]
    m = re.match(r"^(.*?)\s*[:–—]\s*(.+)$", t) or re.match(r"^(.*?)\s+-\s+(.+)$", t)
    if m:
        parts += [m.group(1), m.group(2)] if re.search(r"(book|#|\bvol|\d)", m.group(1), re.I) else [m.group(1)]
    keys = set()
    for p in parts:
        k = _alnum(_LEAD.sub("", p.strip().casefold()))
        if k:
            keys.add(k)
    return keys


def author_key(name: str | None) -> str:
    """'Goodwin, Nathan Dylan' and 'nathan dylan goodwin' give the same key."""
    n = (name or "").strip()
    if "," in n:
        last, _, first = n.partition(",")
        n = f"{first} {last}"
    return _alnum(n)


def _library_by_title(skip_ids: set[str]) -> dict[tuple[str, str], str]:
    """(title key, primary-author key) -> work id, for library works whose book the provider id did not find."""
    rows = db.all(
        """SELECT w.id,w.title,w.subtitle,(SELECT c.name FROM work_contributors wc JOIN contributors c ON c.id=wc.contributor_id
           WHERE wc.work_id=w.id AND wc.role='author' ORDER BY wc.ord,c.name LIMIT 1) author FROM works w""")
    out: dict[tuple[str, str], str] = {}
    for r in rows:
        if r["id"] in skip_ids:
            continue
        a = author_key(r.get("author"))  # "" for an orphan work with no contributor
        for k in title_keys(r["title"]):
            out.setdefault((k, a), r["id"])
    return out


def match_library(provider_works: list[dict[str, Any]]) -> dict[str, str]:
    """provider id -> library work id. The provider id wins; otherwise normalized title plus primary author."""
    ids = [w["id"] for w in provider_works if w.get("id")]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    works = {r["metadata_id"]: r["id"] for r in db.all(f"SELECT id,metadata_id FROM works WHERE metadata_id IN ({marks})", tuple(ids))}  # nosec B608
    if len(works) < len(ids):
        by_title = _library_by_title(set(works.values()))
        for w in provider_works:
            if not w.get("id") or w["id"] in works:
                continue
            authors = [c.get("name") for c in w.get("contributors", []) if isinstance(c, dict) and c.get("name") and c.get("role", "author") == "author"]
            authors = authors or [a for a in (w.get("authors") or []) if isinstance(a, str)]
            if not authors:
                continue
            a = author_key(authors[0])
            for k in title_keys(w.get("title"), [s.get("name") for s in _series_of(w)]):
                # An authorless library work ("The Spyglass File" next to "Spyglass File") still counts as this book.
                hit = by_title.get((k, a)) or by_title.get((k, ""))
                if hit:
                    works[w["id"]] = hit
                    break
    return works


def _library_states(works: dict[str, str], user: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """key -> {work_id, state, owned_kinds} for a {key: library work id} map."""
    out: dict[str, dict[str, Any]] = {}
    if not works:
        return out
    wids = tuple(set(works.values()))
    wmarks = ",".join("?" * len(wids))
    assets = db.all(f"SELECT work_id,kind,status,has_acquisition_intent FROM media_assets WHERE derived_from_asset_id IS NULL AND work_id IN ({wmarks})", wids)  # nosec B608
    open_reqs = {r["work_id"] for r in db.all(f"SELECT work_id FROM requests WHERE user_id=? AND status IN ('pending','approved') AND work_id IN ({wmarks})", (user["id"], *wids))}  # nosec B608
    by_work: dict[str, list[dict[str, Any]]] = {}
    for a in assets:
        by_work.setdefault(a["work_id"], []).append(a)
    for key, wid in works.items():
        rows = by_work.get(wid, [])
        owned = sorted({a["kind"] for a in rows if a["status"] == "owned"})
        wanted = wid in open_reqs or any(a["has_acquisition_intent"] and a["status"] != "owned" for a in rows)
        out[key] = {"work_id": wid, "owned_kinds": owned, "state": "owned" if owned else "requested" if wanted else "in_library"}
    return out


def book_states(provider_works: list[dict[str, Any]], user: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """metadata_id -> {work_id, state, owned_kinds}; state is owned, requested, in_library or missing."""
    ids = [w["id"] for w in provider_works if w.get("id")]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    out = _library_states(match_library(provider_works), user)
    open_meta = {r["metadata_id"] for r in db.all(f"SELECT metadata_id FROM requests WHERE user_id=? AND status IN ('pending','approved') AND metadata_id IN ({marks})", (user["id"], *ids))}  # nosec B608
    for mid in ids:
        if mid in out:
            # A request made from this page may sit on metadata_id alone (no work yet, or a work the title
            # match did not pick): the book is still requested.
            if mid in open_meta and out[mid]["state"] == "in_library":
                out[mid] = {**out[mid], "state": "requested"}
        else:
            out[mid] = {"work_id": None, "owned_kinds": [], "state": "requested" if mid in open_meta else "missing"}
    return out


def _library_only(work_ids: list[str], matched: set[str], user: dict[str, Any]) -> list[dict[str, Any]]:
    """Library works the provider's list lacks, as book rows marked with their library state. The provider
    decides what exists, but nothing the library holds (or the account asked for) may vanish from the page."""
    from . import tagging
    ids = [i for i in dict.fromkeys(work_ids) if i not in matched]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    visible, vparams = tagging.kids_visibility(user)
    rows = db.all(f"SELECT w.id,w.title,w.metadata_id,w.first_publish_date FROM works w WHERE {visible} AND w.id IN ({marks}) ORDER BY COALESCE(w.sort_title,w.title)", (*vparams, *ids))  # nosec B608
    states = _library_states({r["id"]: r["id"] for r in rows}, user)
    mem = {r["work_id"]: r for r in db.all(f"SELECT m.work_id,m.position,s.id sid,s.metadata_id smid,s.name sname FROM series_memberships m JOIN series s ON s.id=m.series_id WHERE m.work_id IN ({marks})", tuple(ids))}  # nosec B608
    out = []
    for r in rows:
        auth = [a["name"] for a in db.all("SELECT c.name FROM work_contributors wc JOIN contributors c ON c.id=wc.contributor_id WHERE wc.work_id=? AND wc.role='author' ORDER BY wc.ord", (r["id"],))]
        m = mem.get(r["id"]) or {}
        out.append({"metadata_id": r["metadata_id"], "title": r["title"], "authors": auth, "year": r.get("first_publish_date"), "cover_url": None,
                    "position": m.get("position"), "in_provider": False, "series_id": m.get("smid"), "series_name": m.get("sname"), **states[r["id"]]})
    return out


def _book(w: dict[str, Any], state: dict[str, Any], position: Any = None) -> dict[str, Any]:
    authors = [c.get("name") for c in w.get("contributors", []) if isinstance(c, dict) and c.get("name") and c.get("role", "author") == "author"]
    return {"metadata_id": w.get("id"), "title": w.get("title"), "authors": authors, "year": w.get("first_publish_date"),
            "cover_url": w.get("cover_url") or w.get("image_url"), "position": position, **state}


def _series_of(w: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in w.get("series", []) if isinstance(s, dict) and s.get("id")]


# A big bibliography (Terry Pratchett) takes the provider far longer than one request may wait. The fetch runs
# in the background, is cached per author, and the page answers with what it has plus a "still loading" note.
AUTHOR_WAIT = 8.0       # seconds one page request waits for the provider before answering partially
AUTHOR_FETCH_TIMEOUT = 260.0  # the provider call itself may run this long in the background
AUTHOR_TTL = 600.0
AUTHOR_PAGE = 60
_authors: dict[str, dict[str, Any]] = {}
_authors_lock = threading.Lock()


def _hydrate(mid: str) -> dict[str, Any]:
    """The cache entry for one provider author, starting the background fetch when there is none (or it is stale)."""
    with _authors_lock:
        ent = _authors.get(mid)
        if ent and (ent["loading"] or time.monotonic() - ent["at"] < AUTHOR_TTL) and not (ent["error"] and not ent["loading"]):
            return ent
        ent = {"loading": True, "error": None, "at": time.monotonic(), "contributor": None, "works": None, "done": threading.Event()}
        _authors[mid] = ent

    def run() -> None:
        try:
            try:  # the quick look: whatever the provider already holds, so the page has a name and books while the full fetch runs
                ent["contributor"] = metadata.get_contributor(mid, hydrate=False)
                ent["works"] = metadata.contributor_works(mid, hydrate=False) or None
            except Exception:
                pass
            ent["works"] = metadata.contributor_works(mid)  # the full fetch hydrates the author too, so the contributor call below is cheap
            try:
                ent["contributor"] = metadata.get_contributor(mid, hydrate=False)
            except Exception:
                pass  # the books arrived; the name and image from the quick look (if any) will do
        except Exception as exc:
            ent["error"] = exc
        finally:
            ent["at"] = time.monotonic()
            ent["loading"] = False
            ent["done"].set()
    threading.Thread(target=run, name=f"author-hydrate-{mid}", daemon=True).start()
    return ent


def clear_author_cache() -> None:
    with _authors_lock:
        _authors.clear()


def _author_library_ids(local: dict[str, Any] | None, name: str | None) -> list[str]:
    """Library works by this author: the mapped contributor, or any contributor whose name is the same person's."""
    cids = {local["id"]} if local else set()
    key = author_key(name)
    if key:
        cids |= {r["id"] for r in db.all("SELECT id,name FROM contributors") if author_key(r["name"]) == key}
    if not cids:
        return []
    marks = ",".join("?" * len(cids))
    return [r["work_id"] for r in db.all(f"SELECT DISTINCT work_id FROM work_contributors WHERE role='author' AND contributor_id IN ({marks})", tuple(cids))]  # nosec B608


def author_page(ident: str, user: dict[str, Any], *, limit: int | None = AUTHOR_PAGE, offset: int = 0, wait: float | None = None) -> dict[str, Any]:
    """`ident` is a library contributor id or a provider contributor id. Books are paged (`limit` None means all, and
    then waits for the provider as long as it takes); while the provider is still answering, the page holds the
    books the library already has by the author and says `loading`."""
    ident = authormerge.resolve_contributor_id(ident)
    local = db.one("SELECT * FROM contributors WHERE id=?", (ident,)) or db.one("SELECT * FROM contributors WHERE metadata_id=?", (ident,))
    mid = local["metadata_id"] if local else ident
    if not mid:
        raise NotFound("Author is not mapped to the metadata provider")
    ent = _hydrate(mid)
    ent["done"].wait(AUTHOR_FETCH_TIMEOUT + 5 if limit is None else AUTHOR_WAIT if wait is None else wait)
    if ent["error"] and not ent["loading"]:
        if isinstance(ent["error"], metadata.httpx.HTTPStatusError) and ent["error"].response.status_code == 404:
            raise NotFound("Author not found")
        if not _author_library_ids(local, (local or {}).get("name")):
            raise ent["error"]
    loading = ent["loading"]
    if loading and limit is None:
        raise TimeoutError("the provider is still loading this author's books")
    contributor = ent["contributor"] or {}
    works = ent["works"] or []
    name = (local or {}).get("name") or contributor.get("name")
    states = book_states(works, user)
    matched = {s["work_id"] for s in states.values() if s.get("work_id")}
    mon = db.one("SELECT * FROM author_monitors WHERE contributor_id=?", (local["id"],)) if local else None
    series: dict[str, dict[str, Any]] = {}
    books = []
    listed: set[str] = set()
    for w in works:
        key = _title_key(w.get("title"))
        if key and key in listed:  # one book the provider lists twice (variant author records)
            continue
        listed.add(key)
        books.append(_book(w, states[w["id"]], next((s.get("position") for s in _series_of(w)), None)))
        for s in _series_of(w):
            series.setdefault(s["id"], {"metadata_id": s["id"], "name": s.get("name"), "books": 0})["books"] += 1
    for b in _library_only(_author_library_ids(local, name), matched, user):
        books.append(b)
        if b.get("series_id"):
            series.setdefault(b["series_id"], {"metadata_id": b["series_id"], "name": b["series_name"], "books": 0})["books"] += 1
    total = len(books)
    page = books if limit is None else books[offset:offset + limit]
    return {"metadata_id": mid, "library_id": local["id"] if local else None, "name": name,
            "image_url": contributor.get("image_url"), "description": contributor.get("description"),
            "monitor": {"policy": mon["policy"], "ebook": bool(mon["ebook"]), "audiobook": bool(mon["audiobook"])} if mon and mon["policy"] != "none" else None,
            "total": total, "offset": offset, "has_more": limit is not None and offset + limit < total, "books": page,
            "loading": loading, "note": "Still loading more of this author's books from the provider; this list will grow." if loading else None,
            "series": sorted(series.values(), key=lambda s: s["name"] or "")}


def series_page(ident: str, user: dict[str, Any]) -> dict[str, Any]:
    row = db.one("SELECT series_id FROM series_aliases WHERE old_id=?", (ident,))
    ident = row["series_id"] if row else ident  # a merged-away series id or provider id still opens the survivor
    local = db.one("SELECT * FROM series WHERE id=?", (ident,)) or db.one("SELECT * FROM series WHERE metadata_id=?", (ident,))
    mid = local["metadata_id"] if local else ident
    if not mid:
        raise NotFound("Series is not mapped to the metadata provider")
    detail = metadata.get_series(mid)
    works = detail.get("works", [])
    states = book_states(works, user)
    matched = {s["work_id"] for s in states.values() if s.get("work_id")}
    mon = db.one("SELECT * FROM series_monitors WHERE series_id=?", (local["id"],)) if local else None
    books = [_book(w, states[w["id"]], w.get("position")) for w in works]
    if local:
        books += _library_only([r["work_id"] for r in db.all("SELECT work_id FROM series_memberships WHERE series_id=?", (local["id"],))], matched, user)
    return {"metadata_id": mid, "library_id": local["id"] if local else None, "name": (local or {}).get("name") or detail.get("name"),
            "monitor": {"policy": mon["policy"], "ebook": bool(mon["ebook"]), "audiobook": bool(mon["audiobook"])} if mon and mon["policy"] != "none" else None,
            "total": len(books), "books": books}


PROVIDER_GROUP_MAX = 30  # openreads rejects a larger limit on /contributors and /series


def search_groups(q: str, limit: int, offset: int, user: dict[str, Any]) -> dict[str, Any]:
    """Authors and series for the typed words. Each group fails alone. The provider does
    not page these two groups: only the first page (offset 0) has items, and the limit
    sent to it never exceeds PROVIDER_GROUP_MAX."""
    out: dict[str, Any] = {"authors": [], "series": [], "errors": []}
    if offset > 0:
        return out
    limit = max(1, min(limit, PROVIDER_GROUP_MAX))
    try:
        seen_names: set[str] = set()
        for a in metadata.search_contributors(q, limit)[:limit]:
            if norm_name(a.get("name")) in seen_names:  # variant record of an author already listed
                continue
            seen_names.add(norm_name(a.get("name")))
            lib = db.one("SELECT id FROM contributors WHERE metadata_id=?", (a["id"],)) \
                or db.one("SELECT contributor_id id FROM contributor_aliases WHERE old_id=?", (a["id"],))
            mon = db.one("SELECT policy FROM author_monitors WHERE contributor_id=?", (lib["id"],)) if lib else None
            if not out["authors"]:
                _hydrate(a["id"])  # warm the top hit: the click that follows finds the fetch already under way
            out["authors"].append({"metadata_id": a["id"], "library_id": lib["id"] if lib else None, "name": a.get("name"),
                                   "work_count": a.get("work_count"), "image_url": a.get("image_url"),
                                   "monitored": bool(mon and mon["policy"] != "none")})
    except Exception:
        out["errors"].append("authors")
    try:
        for s in metadata.search_series(q, limit)[:limit]:
            lib = db.one("SELECT id FROM series WHERE metadata_id=?", (s["id"],))
            mon = db.one("SELECT policy FROM series_monitors WHERE series_id=?", (lib["id"],)) if lib else None
            out["series"].append({"metadata_id": s["id"], "library_id": lib["id"] if lib else None, "name": s.get("name"),
                                  "work_count": s.get("work_count"), "monitored": bool(mon and mon["policy"] != "none")})
    except Exception:
        out["errors"].append("series")
    return out
