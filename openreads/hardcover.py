"""Hardcover GraphQL client -- the primary source for series and series position, and
for filling an author's bibliography where Open Library has gaps.

Open Library has no series search and little series data (found for Nathan Dylan
Goodwin: no work with series data, two of his books missing). Hardcover
(https://api.hardcover.app/v1/graphql, free, needs a token from hardcover.app/account/api,
set as HARDCOVER_API_KEY) has books, authors and series. Open Library stays the fallback:
every function here returns [] when Hardcover is off, rate limited or failing, and the
callers then use what Open Library gave.

Books Hardcover knows and Open Library does not get a synthetic work key `HC<book id>`
(see is_synthetic); nothing calls Open Library for those.
"""
import json
import logging
import os
import re
import threading
import time

import httpx

import aliases

log = logging.getLogger("openreads")

URL = os.environ.get("HARDCOVER_URL", "https://api.hardcover.app/v1/graphql")
API_KEY = os.environ.get("HARDCOVER_API_KEY", "").strip()
ENABLED = bool(API_KEY) and os.environ.get("HARDCOVER_ENABLED", "1").lower() not in ("0", "false", "no", "off")
UA = "openreads-metadata-bridge/1.0 (self-hosted; series enrichment)"
MIN_INTERVAL = float(os.environ.get("HARDCOVER_MIN_INTERVAL", "1.1"))  # API allows 60 requests a minute
BACKOFF_SECONDS = 60
MAX_BOOKS = 300

SYNTHETIC_PREFIX = "HC"

_client = httpx.Client(timeout=15.0, headers={"User-Agent": UA})
_lock = threading.Lock()
_last = 0.0
_backoff_until = 0.0


def is_synthetic(ol_key) -> bool:
    return bool(ol_key) and re.fullmatch(SYNTHETIC_PREFIX + r"\d+", str(ol_key)) is not None


def enabled() -> bool:
    return ENABLED and time.time() >= _backoff_until


def _auth():
    return API_KEY if API_KEY.lower().startswith("bearer ") else f"Bearer {API_KEY}"


def _query(gql: str, variables: dict):
    """The `data` object, or None on any failure (never raises)."""
    global _last, _backoff_until
    if not enabled():
        return None
    with _lock:
        wait = _last + MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last = time.time()
    try:
        r = _client.post(URL, json={"query": gql, "variables": variables}, headers={"Authorization": _auth()})
        if r.status_code in (429, 502, 503, 504):
            _backoff_until = time.time() + BACKOFF_SECONDS
            return None
        r.raise_for_status()
        body = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("hardcover request failed: %s", exc)
        return None
    if body.get("errors"):
        log.warning("hardcover returned errors: %s", str(body["errors"])[:200])
        return None
    return body.get("data")


_BOOK_FIELDS = """id title release_year users_count
  contributions { author { name } }
  book_series { position series { id name } }"""


def _norm_position(value):
    if value is None:
        return None
    text = f"{value:g}" if isinstance(value, (int, float)) else str(value).strip()
    return text or None


def _book(raw: dict) -> dict:
    return {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "year": raw.get("release_year"),
        "authors": [c["author"]["name"] for c in raw.get("contributions") or [] if c.get("author") and c["author"].get("name")],
        "series": [{"name": bs["series"]["name"], "position": _norm_position(bs.get("position"))}
                   for bs in raw.get("book_series") or [] if bs.get("series") and bs["series"].get("name")],
    }


def _hits(data) -> list:
    """The `document` objects of a Hardcover `search` response."""
    results = ((data or {}).get("search") or {}).get("results") or {}
    if isinstance(results, str):
        try:
            results = json.loads(results)
        except ValueError:
            return []
    return [h["document"] for h in results.get("hits") or [] if isinstance(h, dict) and isinstance(h.get("document"), dict)]


def _omnibus(title) -> bool:
    return " / " in (title or "")


def author_books(name: str) -> list:
    """Every book Hardcover lists for the person called `name` (all variant author
    records with the same normalized name are merged), most-read first, each
    {id, title, year, authors, series: [{name, position}]}. Omnibus editions are skipped."""
    want = aliases.normalize_name(name)
    if not want:
        return []
    found = _query(
        """query($q: String!) { search(query: $q, query_type: "Author", per_page: 10) { results } }""",
        {"q": name.strip()},
    )
    ids = []
    for doc in _hits(found):
        try:
            if aliases.normalize_name(doc.get("name")) == want:
                ids.append(int(doc["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not ids:
        return []
    data = _query(
        """query($ids: [Int!]!) { books(where: {contributions: {author_id: {_in: $ids}}}, order_by: {users_count: desc}, limit: %d) { %s } }""" % (MAX_BOOKS, _BOOK_FIELDS),
        {"ids": ids},
    )
    out, seen = [], set()
    for b in (data or {}).get("books") or []:
        if b.get("id") not in seen and not _omnibus(b.get("title")):
            seen.add(b["id"])
            out.append(_book(b))
    return out


def search_series(query: str, limit: int = 10) -> list:
    """Series whose name matches the query: [{name, works: [{title, authors, position, id}]}]."""
    found = _query(
        """query($q: String!, $n: Int!) { search(query: $q, query_type: "Series", per_page: $n) { results } }""",
        {"q": query.strip(), "n": limit},
    )
    ids = []
    for doc in _hits(found):
        try:
            ids.append(int(doc["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not ids:
        return []
    data = _query(
        """query($ids: [Int!]!) { series(where: {id: {_in: $ids}}) {
             id name book_series(order_by: {position: asc}) { position book { id title contributions { author { name } } } } } }""",
        {"ids": ids},
    )
    by_id = {s.get("id"): s for s in (data or {}).get("series") or []}
    out = []
    for i in ids:
        s = by_id.get(i)
        if not s:
            continue
        works = []
        for bs in s.get("book_series") or []:
            b = bs.get("book")
            if not b or not b.get("title") or _omnibus(b["title"]):
                continue
            works.append({"id": b.get("id"), "title": b["title"], "position": _norm_position(bs.get("position")),
                          "authors": [c["author"]["name"] for c in b.get("contributions") or [] if c.get("author")]})
        if works:
            out.append({"name": s["name"], "works": works})
    return out


def _search_books_once(query: str, limit: int) -> list:
    data = _query(
        """query($q: String!, $n: Int!) { search(query: $q, query_type: "Book", per_page: $n) { results } }""",
        {"q": query.strip(), "n": min(limit, 25)},
    )
    out = []
    for doc in _hits(data):
        if not doc.get("id") or not doc.get("title") or _omnibus(doc["title"]):
            continue
        out.append({"id": doc["id"], "title": doc["title"], "year": doc.get("release_year"),
                    "authors": [a for a in doc.get("author_names") or [] if a]})
    return out


def _covers(book: dict, words: list) -> bool:
    text = " ".join([book["title"], *book["authors"]]).lower()
    return all(w in text for w in words)


MAX_SPLIT_QUERIES = 6


def search_books(query: str, limit: int = 10) -> list:
    """Books matching a free-text query (title and author words in any order), best
    match first: [{id, title, year, authors}]. Omnibus editions are skipped.

    Hardcover's search matches the words inside one field, so "Last Ride Craig Alanson"
    can miss a book that "Last Ride" finds. When no hit carries every query word, the
    query is split into a leading and a trailing part (title then author, or author then
    title), each searched on its own, and only books covering every word are kept."""
    raw = query.split()
    words = [w.lower() for w in raw]
    found = _search_books_once(query, limit)
    if len(words) < 2 or any(_covers(b, words) for b in found):
        return found
    seen = {b["id"] for b in found}
    covering = []
    parts = [p for k in range(1, len(raw)) for p in (raw[:k], raw[k:])][:MAX_SPLIT_QUERIES]
    for part in parts:
        for b in _search_books_once(" ".join(part), 25):
            if b["id"] not in seen and _covers(b, words):
                seen.add(b["id"])
                covering.append(b)
        if covering:
            break
    return covering + found
