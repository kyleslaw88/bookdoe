"""Metadata source plugins: registry, per-source configuration and enrichment pipeline.

A metadata source is any object with a non-empty ``name`` and two methods:

- ``search(query)`` returns a list of candidate dicts (best first);
- ``get_details(identifier)`` returns one enriched metadata dict, or None.

Every candidate and detail dict uses the common shape built by ``metadata_record``;
a candidate's ``source_id`` is the identifier its own source's ``get_details`` accepts.
Open Library and Google Books ship built in. Extra sources are Python files (or
packages) in the plugin directory (``BOOKDOE_PLUGIN_DIR``, default ``<data dir>/plugins``)
that expose ``METADATA_SOURCES``: a list of source classes or instances. A plugin that
fails to import or lacks a required method is logged and skipped; it never stops startup.

Per-source settings live in ``<plugin dir>/sources.json``::

    {"enrich_on_import": false,
     "sources": {"googlebooks": {"enabled": true, "priority": 20, "api_key": "...",
                                 "rate_limit_per_minute": 60}}}
"""
from __future__ import annotations

import importlib.util
import json
import logging
import re
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .. import db
from ..config import settings

log = logging.getLogger(__name__)

REQUIRED_METHODS = ("search", "get_details")
CONFIG_FILE = "sources.json"
UA = "bookdoe/0.1 (metadata plugins)"
DEFAULT_TIMEOUT = 10.0
SEARCH_LIMIT = 10

# Scalar fields merged one value at a time; list fields take the first non-empty list.
SCALAR_FIELDS = ("title", "subtitle", "description", "publisher", "publication_date", "language", "page_count", "cover_url")
LIST_FIELDS = ("authors", "series", "subjects")

# Merged field -> works column an enrichment may fill when it is empty and unlocked.
WORK_COLUMNS = {"subtitle": "subtitle", "description": "description", "publication_date": "first_publish_date",
                "language": "primary_language", "cover_url": "cover_url"}

# Module hooks so tests can drive the rate limiter without wall-clock sleeps.
_now = time.monotonic
_sleep = time.sleep


class PluginError(Exception):
    """A plugin that cannot be registered (missing methods, no name, duplicate)."""


def metadata_record(source: str, **fields: Any) -> dict[str, Any]:
    """A metadata dict in the common shape, empty fields included."""
    out: dict[str, Any] = {f: None for f in SCALAR_FIELDS}
    out.update({f: [] for f in LIST_FIELDS})
    out.update({"identifiers": [], "source": source, "source_id": None})
    out.update({k: v for k, v in fields.items() if v is not None})
    return out


def normalize_isbn(value: str | None) -> str | None:
    """Digits (and a trailing X) of an ISBN-10/13, or None when it is not one."""
    if not value:
        return None
    raw = re.sub(r"[^0-9Xx]", "", str(value)).upper()
    return raw if len(raw) in (10, 13) and raw[:-1].isdigit() else None


def _isbn_from_identifier(identifier: str) -> str | None:
    text = str(identifier).strip()
    if text.lower().startswith("isbn:"):
        return normalize_isbn(text[5:])
    return normalize_isbn(text) if re.fullmatch(r"[0-9\-\sXx]+", text) else None


# ── Configuration ──────────────────────────────────────────────────────

@dataclass
class SourceConfig:
    enabled: bool = True
    priority: int = 100
    api_key: str = ""
    # 0 means no limit; otherwise calls to the source are spaced 60/N seconds apart.
    rate_limit_per_minute: float = 0.0


def plugin_dir() -> Path:
    """Directory scanned for metadata source plugins."""
    return settings.plugin_dir or settings.data_dir / "plugins"


def load_config(path: Path | None = None) -> dict[str, Any]:
    """The plugin configuration file, or an empty one when absent or unreadable."""
    path = path or plugin_dir() / CONFIG_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("metadata plugins: ignoring unreadable config %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def source_config(source: Any, config: dict[str, Any] | None = None) -> SourceConfig:
    """Effective settings for one source: its defaults overlaid with the config file."""
    cfg = SourceConfig(priority=int(getattr(source, "default_priority", 100)),
                       api_key=str(getattr(source, "default_api_key", lambda: "")() or ""))
    raw = ((config if config is not None else load_config()).get("sources") or {}).get(source.name) or {}
    if not isinstance(raw, dict):
        return cfg
    try:
        if "enabled" in raw:
            cfg.enabled = bool(raw["enabled"])
        if "priority" in raw:
            cfg.priority = int(raw["priority"])
        if raw.get("api_key"):
            cfg.api_key = str(raw["api_key"])
        if "rate_limit_per_minute" in raw:
            cfg.rate_limit_per_minute = max(0.0, float(raw["rate_limit_per_minute"]))
    except (TypeError, ValueError) as exc:
        log.warning("metadata plugins: bad config for source %r: %s", source.name, exc)
    return cfg


class RateLimiter:
    """Spaces calls to one source at least 60/rate seconds apart."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: float | None = None

    def wait(self, per_minute: float) -> None:
        if per_minute <= 0:
            return
        interval = 60.0 / per_minute
        with self._lock:
            now = _now()
            if self._last is not None and now - self._last < interval:
                _sleep(interval - (now - self._last))
                now = _now()
            self._last = now


# ── Interface and built-in sources ─────────────────────────────────────

class MetadataSource(ABC):
    """Base class for metadata sources; plugins may subclass it or just duck-type it."""

    name: str = ""
    default_priority: int = 100
    # Set by tests to an httpx.MockTransport; None means the real network.
    transport: httpx.BaseTransport | None = None
    config: SourceConfig

    def __init__(self) -> None:
        self.config = SourceConfig(priority=self.default_priority)

    @abstractmethod
    def search(self, query: str) -> list[dict[str, Any]]:
        """Candidate matches for a free-text or ``isbn:`` query, best first."""

    @abstractmethod
    def get_details(self, identifier: str) -> dict[str, Any] | None:
        """Enriched metadata for one work, or None when the source does not know it."""

    def default_api_key(self) -> str:
        return ""

    def _client(self, base_url: str) -> httpx.Client:
        return httpx.Client(base_url=base_url, headers={"User-Agent": UA}, timeout=DEFAULT_TIMEOUT,
                            transport=self.transport)


class OpenLibrarySource(MetadataSource):
    name = "openlibrary"
    default_priority = 10
    BASE = "https://openlibrary.org"

    def search(self, query: str) -> list[dict[str, Any]]:
        isbn = _isbn_from_identifier(query)
        with self._client(self.BASE) as c:
            r = c.get("/search.json", params={"q": f"isbn:{isbn}" if isbn else query, "limit": SEARCH_LIMIT})
            r.raise_for_status()
            docs = r.json().get("docs") or []
        return [self._map_doc(d) for d in docs if isinstance(d, dict)]

    def get_details(self, identifier: str) -> dict[str, Any] | None:
        isbn = _isbn_from_identifier(identifier)
        with self._client(self.BASE) as c:
            if isbn:
                r = c.get("/api/books", params={"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"})
                r.raise_for_status()
                book = r.json().get(f"ISBN:{isbn}")
                return self._map_book(book, isbn) if isinstance(book, dict) else None
            olid = str(identifier).strip().rstrip("/").split("/")[-1]
            if not re.fullmatch(r"OL\d+W", olid):
                return None
            r = c.get(f"/works/{olid}.json")
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return self._map_work(r.json(), olid)

    def _map_doc(self, doc: dict[str, Any]) -> dict[str, Any]:
        olid = (doc.get("key") or "").rstrip("/").split("/")[-1] or None
        identifiers = [{"namespace": "isbn", "value": v} for v in (doc.get("isbn") or [])[:5]]
        if olid:
            identifiers.append({"namespace": "openlibrary_work", "value": olid})
        return metadata_record(
            self.name,
            title=doc.get("title"),
            subtitle=doc.get("subtitle"),
            authors=list(doc.get("author_name") or []),
            publication_date=str(doc["first_publish_year"]) if doc.get("first_publish_year") else None,
            cover_url=f"https://covers.openlibrary.org/b/id/{doc['cover_i']}-L.jpg" if doc.get("cover_i") else None,
            identifiers=identifiers,
            source_id=olid,
        )

    def _map_book(self, book: dict[str, Any], isbn: str) -> dict[str, Any]:
        ids = book.get("identifiers") or {}
        identifiers = [{"namespace": "isbn", "value": v} for v in (ids.get("isbn_13") or []) + (ids.get("isbn_10") or [])]
        works = [w.get("key", "").rstrip("/").split("/")[-1] for w in book.get("works") or [] if isinstance(w, dict)]
        identifiers += [{"namespace": "openlibrary_work", "value": w} for w in works if w]
        cover = book.get("cover") or {}
        notes = book.get("notes")
        return metadata_record(
            self.name,
            title=book.get("title"),
            subtitle=book.get("subtitle"),
            authors=[a["name"] for a in book.get("authors") or [] if isinstance(a, dict) and a.get("name")],
            publisher=next((p["name"] for p in book.get("publishers") or [] if isinstance(p, dict) and p.get("name")), None),
            publication_date=book.get("publish_date"),
            page_count=book.get("number_of_pages"),
            subjects=[s["name"] for s in book.get("subjects") or [] if isinstance(s, dict) and s.get("name")][:20],
            description=notes.get("value") if isinstance(notes, dict) else notes,
            cover_url=cover.get("large") or cover.get("medium"),
            identifiers=identifiers or [{"namespace": "isbn", "value": isbn}],
            source_id=f"isbn:{isbn}",
        )

    def _map_work(self, work: dict[str, Any], olid: str) -> dict[str, Any]:
        desc = work.get("description")
        covers = [c for c in work.get("covers") or [] if isinstance(c, int) and c > 0]
        return metadata_record(
            self.name,
            title=work.get("title"),
            subtitle=work.get("subtitle"),
            description=desc.get("value") if isinstance(desc, dict) else desc,
            publication_date=work.get("first_publish_date"),
            subjects=[s for s in work.get("subjects") or [] if isinstance(s, str)][:20],
            cover_url=f"https://covers.openlibrary.org/b/id/{covers[0]}-L.jpg" if covers else None,
            identifiers=[{"namespace": "openlibrary_work", "value": olid}],
            source_id=olid,
        )


class GoogleBooksSource(MetadataSource):
    name = "googlebooks"
    default_priority = 20
    BASE = "https://www.googleapis.com"

    def default_api_key(self) -> str:
        return settings.google_books_api_key

    def _params(self, **params: Any) -> dict[str, Any]:
        if self.config.api_key:
            params["key"] = self.config.api_key
        return params

    def search(self, query: str) -> list[dict[str, Any]]:
        isbn = _isbn_from_identifier(query)
        with self._client(self.BASE) as c:
            r = c.get("/books/v1/volumes", params=self._params(q=f"isbn:{isbn}" if isbn else query, maxResults=SEARCH_LIMIT))
            r.raise_for_status()
            items = r.json().get("items") or []
        return [self._map(i) for i in items if isinstance(i, dict)]

    def get_details(self, identifier: str) -> dict[str, Any] | None:
        isbn = _isbn_from_identifier(identifier)
        if isbn:
            found = self.search(f"isbn:{isbn}")
            return found[0] if found else None
        volume_id = str(identifier).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", volume_id):
            return None
        with self._client(self.BASE) as c:
            r = c.get(f"/books/v1/volumes/{volume_id}", params=self._params())
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return self._map(r.json())

    def _map(self, item: dict[str, Any]) -> dict[str, Any]:
        info = item.get("volumeInfo") or {}
        identifiers = []
        for ident in info.get("industryIdentifiers") or []:
            if ident.get("type") in ("ISBN_13", "ISBN_10") and ident.get("identifier"):
                identifiers.append({"namespace": "isbn", "value": ident["identifier"]})
        if item.get("id"):
            identifiers.append({"namespace": "googlebooks", "value": item["id"]})
        links = info.get("imageLinks") or {}
        cover = links.get("thumbnail") or links.get("smallThumbnail")
        return metadata_record(
            self.name,
            title=info.get("title"),
            subtitle=info.get("subtitle"),
            authors=list(info.get("authors") or []),
            publisher=info.get("publisher"),
            publication_date=info.get("publishedDate"),
            description=info.get("description"),
            page_count=info.get("pageCount"),
            language=info.get("language"),
            subjects=list(info.get("categories") or []),
            cover_url=cover.replace("http://", "https://") if cover else None,
            identifiers=identifiers,
            source_id=item.get("id"),
        )


BUILTIN_SOURCES: tuple[type[MetadataSource], ...] = (OpenLibrarySource, GoogleBooksSource)


# ── Registry ───────────────────────────────────────────────────────────

def validate_source(obj: Any, origin: str = "builtin") -> None:
    """Raise PluginError unless ``obj`` (a class or instance) implements the metadata source interface."""
    label = getattr(obj, "__name__", type(obj).__name__)
    missing = [m for m in REQUIRED_METHODS if not callable(getattr(obj, m, None))]
    abstract = sorted(getattr(obj, "__abstractmethods__", ()) or ())
    missing += [m for m in abstract if m not in missing]
    if missing:
        raise PluginError(f"metadata plugin {label!r} from {origin} is missing required method(s): {', '.join(missing)}")
    name = getattr(obj, "name", None)
    if not isinstance(name, str) or not name.strip():
        raise PluginError(f"metadata plugin {label!r} from {origin} has no 'name'")


class PluginRegistry:
    """Metadata sources by name, plus the load errors met while discovering them."""

    def __init__(self) -> None:
        self.sources: dict[str, Any] = {}
        self.origins: dict[str, str] = {}
        self.errors: list[dict[str, str]] = []
        self._limiters: dict[str, RateLimiter] = {}

    def register(self, source: Any, origin: str = "builtin") -> Any:
        """Validate and add one source (class or instance); returns the instance."""
        validate_source(source, origin)
        if isinstance(source, type):
            source = source()
            validate_source(source, origin)
        if source.name in self.sources:
            raise PluginError(f"metadata plugin {source.name!r} from {origin} duplicates one from {self.origins[source.name]}")
        self.sources[source.name] = source
        self.origins[source.name] = origin
        self._limiters[source.name] = RateLimiter()
        return source

    def _fail(self, origin: str, message: str) -> None:
        log.error("metadata plugins: %s", message)
        self.errors.append({"origin": origin, "error": message})

    def load_directory(self, path: Path) -> list[str]:
        """Import every plugin file/package in ``path``; returns the names registered."""
        loaded: list[str] = []
        if not path.is_dir():
            return loaded
        for entry in sorted(path.iterdir()):
            if entry.name.startswith((".", "_")):
                continue
            if entry.is_file() and entry.suffix == ".py":
                target = entry
            elif entry.is_dir() and (entry / "__init__.py").is_file():
                target = entry / "__init__.py"
            else:
                continue
            origin = str(entry)
            try:
                module = _import_plugin(entry.stem if entry.is_file() else entry.name, target)
            except Exception as exc:
                self._fail(origin, f"plugin {entry.name} failed to load: {exc.__class__.__name__}: {exc}")
                continue
            found = getattr(module, "METADATA_SOURCES", None)
            if not isinstance(found, (list, tuple)) or not found:
                self._fail(origin, f"plugin {entry.name} defines no METADATA_SOURCES list")
                continue
            for item in found:
                try:
                    loaded.append(self.register(item, origin).name)
                except Exception as exc:
                    self._fail(origin, str(exc) if isinstance(exc, PluginError) else
                               f"plugin {entry.name} failed to load: {exc.__class__.__name__}: {exc}")
        return loaded

    def configured(self, config: dict[str, Any] | None = None) -> list[Any]:
        """Enabled sources in priority order (lowest number first), each with its config applied."""
        config = load_config() if config is None else config
        out = []
        for source in self.sources.values():
            cfg = source_config(source, config)
            try:
                source.config = cfg
            except AttributeError:
                pass
            if cfg.enabled:
                out.append((cfg.priority, source.name, source))
        return [s for _, _, s in sorted(out, key=lambda t: (t[0], t[1]))]

    def call(self, source: Any, method: str, arg: str) -> Any:
        """Invoke one interface method on a source, honouring its rate limit."""
        cfg = getattr(source, "config", None)
        self._limiters.setdefault(source.name, RateLimiter()).wait(getattr(cfg, "rate_limit_per_minute", 0.0) or 0.0)
        return getattr(source, method)(arg)

    def describe(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        """Sources, their effective settings (key presence only) and load errors."""
        config = load_config() if config is None else config
        rows = []
        for name, source in self.sources.items():
            cfg = source_config(source, config)
            rows.append({"name": name, "origin": self.origins[name], "enabled": cfg.enabled, "priority": cfg.priority,
                         "api_key_set": bool(cfg.api_key), "rate_limit_per_minute": cfg.rate_limit_per_minute})
        rows.sort(key=lambda r: (r["priority"], r["name"]))
        return {"plugin_dir": str(plugin_dir()), "enrich_on_import": bool(config.get("enrich_on_import")),
                "sources": rows, "errors": list(self.errors)}


def _import_plugin(name: str, path: Path):
    module_name = f"bookdoe_plugins.{re.sub(r'[^0-9A-Za-z_]', '_', name)}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


_registry: PluginRegistry | None = None
_registry_lock = threading.Lock()


def load_plugins(path: Path | None = None) -> PluginRegistry:
    """Build a fresh registry: built-in sources, then the plugin directory. Never raises."""
    registry = PluginRegistry()
    for cls in BUILTIN_SOURCES:
        registry.register(cls)
    try:
        registry.load_directory(path or plugin_dir())
    except Exception as exc:  # an unreadable directory must not stop the app
        registry._fail(str(path or plugin_dir()), f"plugin directory could not be read: {exc}")
    loaded = [n for n, o in registry.origins.items() if o != "builtin"]
    log.info("metadata plugins: %d source(s) (%d from plugins), %d load error(s)",
             len(registry.sources), len(loaded), len(registry.errors))
    global _registry
    with _registry_lock:
        _registry = registry
    return registry


def get_registry() -> PluginRegistry:
    """The process registry, loaded on first use."""
    with _registry_lock:
        current = _registry
    return current or load_plugins()


# ── Enrichment pipeline ────────────────────────────────────────────────

@dataclass
class EnrichmentResult:
    ok: bool
    metadata: dict[str, Any] = field(default_factory=dict)
    # Which source supplied each merged field.
    field_sources: dict[str, str] = field(default_factory=dict)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "metadata": self.metadata, "field_sources": self.field_sources,
                "attempts": self.attempts, "error": self.error}


def _norm(text: str | None) -> str:
    return re.sub(r"[^0-9a-z]+", " ", (text or "").casefold()).strip()


def _candidate_score(c: dict[str, Any], title: str | None, authors: list[str]) -> float:
    score = 0.0
    if title and _norm(c.get("title")) == _norm(title):
        score += 2.0
    elif title and _norm(title) and _norm(title) in _norm(c.get("title")):
        score += 1.0
    wanted = {_norm(a) for a in authors if a}
    if wanted and wanted & {_norm(a) for a in c.get("authors") or []}:
        score += 1.0
    return score


def _lookup(registry: PluginRegistry, source: Any, isbn: str | None, title: str | None, authors: list[str]) -> dict[str, Any] | None:
    if isbn:
        details = registry.call(source, "get_details", f"isbn:{isbn}")
        if details:
            return details
    if not title:
        return None
    query = " ".join([title, *authors[:1]])
    candidates = registry.call(source, "search", query) or []
    scored = [(s, c) for c in candidates if isinstance(c, dict) and (s := _candidate_score(c, title, authors)) >= 2.0]
    if not scored:
        return None
    best = max(scored, key=lambda t: t[0])[1]
    if best.get("source_id"):
        return registry.call(source, "get_details", str(best["source_id"])) or best
    return best


def merge(results: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, str]]:
    """Merge per-source results given in priority order: the first non-empty value of each field wins."""
    merged = metadata_record("merged")
    merged.pop("source_id")
    origin: dict[str, str] = {}
    for r in results:
        src = str(r.get("source") or "?")
        for f in SCALAR_FIELDS:
            if merged[f] in (None, "") and r.get(f) not in (None, ""):
                merged[f], origin[f] = r[f], src
        for f in LIST_FIELDS:
            if not merged[f] and r.get(f):
                merged[f], origin[f] = list(r[f]), src
        seen = {(i["namespace"], str(i["value"])) for i in merged["identifiers"]}
        for ident in r.get("identifiers") or []:
            if isinstance(ident, dict) and ident.get("namespace") and ident.get("value"):
                key = (ident["namespace"], str(ident["value"]))
                if key not in seen:
                    seen.add(key)
                    merged["identifiers"].append({"namespace": key[0], "value": key[1]})
    merged["sources"] = list(dict.fromkeys(str(r.get("source")) for r in results))
    return merged, origin


def enrich(*, isbn: str | None = None, title: str | None = None, authors: list[str] | None = None,
           registry: PluginRegistry | None = None) -> EnrichmentResult:
    """Ask every enabled source in priority order and merge what they found.

    One source raising never stops the others; when none produce a result the outcome
    is ``ok=False`` with an error naming each source's failure, never an exception.
    """
    registry = registry or get_registry()
    isbn = normalize_isbn(isbn)
    authors = [a for a in (authors or []) if a]
    if not isbn and not (title or "").strip():
        return EnrichmentResult(False, error="nothing to look up: no ISBN or title")
    sources = registry.configured()
    if not sources:
        return EnrichmentResult(False, error="no metadata sources are enabled")
    attempts: list[dict[str, Any]] = []
    found: list[dict[str, Any]] = []
    for source in sources:
        try:
            result = _lookup(registry, source, isbn, title, authors)
        except Exception as exc:
            log.warning("metadata enrichment: source %r failed: %s: %s", source.name, exc.__class__.__name__, exc)
            attempts.append({"source": source.name, "status": "error", "error": f"{exc.__class__.__name__}: {exc}"})
            continue
        if isinstance(result, dict) and any(result.get(f) for f in (*SCALAR_FIELDS, *LIST_FIELDS)):
            result = {**result, "source": result.get("source") or source.name}
            found.append(result)
            attempts.append({"source": source.name, "status": "found"})
        else:
            attempts.append({"source": source.name, "status": "not_found"})
    if not found:
        failed = [a for a in attempts if a["status"] == "error"]
        if len(failed) == len(attempts):
            error = "all metadata sources failed: " + "; ".join(f"{a['source']}: {a['error']}" for a in failed)
        else:
            error = "no metadata source found a match"
        return EnrichmentResult(False, attempts=attempts, error=error)
    merged, origin = merge(found)
    return EnrichmentResult(True, merged, origin, attempts)


def enrich_work(work_id: str, *, registry: PluginRegistry | None = None) -> dict[str, Any]:
    """Enrich one library work: record every merged value as evidence and fill empty, unlocked fields."""
    from . import covers, metadata, observations

    work = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not work:
        raise ValueError("Work not found")
    isbns = covers.work_isbns(work_id)
    result = enrich(isbn=isbns[0] if isbns else None, title=work["title"],
                    authors=metadata._work_authors(work_id), registry=registry)
    out = {"work_id": work_id, **result.as_dict(), "applied": []}
    if not result.ok:
        db.add_history("metadata.enrich_failed", f"Metadata enrichment found nothing for {work['title']}",
                       work_id=work_id, data={"error": result.error, "attempts": result.attempts})
        return out

    def apply(conn):
        t = db.now()
        applied = []
        for f, column in WORK_COLUMNS.items():
            value = result.metadata.get(f)
            if value in (None, ""):
                continue
            src = f"plugin:{result.field_sources.get(f, '?')}"
            fill = not work.get(column) and not observations.is_locked(conn, "work", work_id, column)
            if fill:
                conn.execute(f"UPDATE works SET {column}=?,updated_at=? WHERE id=?", (str(value), t, work_id))  # nosec B608
                applied.append(column)
            observations.record(conn, "work", work_id, column, value, src, applied=fill, t=t)
        return applied

    out["applied"] = db.tx_retry(apply)
    db.add_history("metadata.enriched", f"Metadata enriched for {work['title']} from {', '.join(result.metadata['sources'])}",
                   work_id=work_id, data={"applied": out["applied"], "field_sources": result.field_sources})
    return out


def enrich_after_import(work_id: str | None) -> dict[str, Any] | None:
    """Run enrichment for a freshly imported work when ``enrich_on_import`` is on; never raises."""
    if not work_id or not load_config().get("enrich_on_import"):
        return None
    try:
        return enrich_work(work_id)
    except Exception:
        log.warning("metadata enrichment after import failed", exc_info=True)
        return None
