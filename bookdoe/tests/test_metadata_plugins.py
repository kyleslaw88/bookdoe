"""Metadata source plugins: registry, built-in sources, per-source config, enrichment (#444).

No test touches the network: the built-in sources take an ``httpx.MockTransport``
through their ``transport`` attribute, answering with bodies shaped like the real
Open Library and Google Books replies for Dune (ISBN 9780441013593).
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import metadata_plugins as mp

ISBN = "9780441013593"

OPENLIBRARY_BOOK = {
    f"ISBN:{ISBN}": {
        "title": "Dune",
        "authors": [{"url": "https://openlibrary.org/authors/OL79034A/Frank_Herbert", "name": "Frank Herbert"}],
        "publishers": [{"name": "Ace Books"}],
        "publish_date": "2005",
        "number_of_pages": 528,
        "subjects": [{"name": "Science fiction"}, {"name": "Dune (Imaginary place)"}],
        "identifiers": {"isbn_13": [ISBN], "isbn_10": ["0441013597"], "openlibrary": ["OL7353617M"]},
        "works": [{"key": "/works/OL893415W"}],
        "cover": {"large": "https://covers.openlibrary.org/b/id/12345-L.jpg"},
    }
}

GOOGLE_VOLUMES = {
    "kind": "books#volumes",
    "totalItems": 1,
    "items": [{
        "id": "B1hSG45JCX4C",
        "volumeInfo": {
            "title": "Dune",
            "authors": ["Frank Herbert"],
            "publisher": "Penguin",
            "publishedDate": "2005-08-02",
            "description": "Set on the desert planet Arrakis, Dune is the story of Paul Atreides.",
            "industryIdentifiers": [{"type": "ISBN_10", "identifier": "0441013597"},
                                    {"type": "ISBN_13", "identifier": ISBN}],
            "pageCount": 528,
            "categories": ["Fiction"],
            "language": "en",
            "imageLinks": {"thumbnail": "http://books.google.com/books/content?id=B1hSG45JCX4C&printsec=frontcover"},
        },
    }],
}


def _openlibrary_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/books":
        assert request.url.params["bibkeys"] == f"ISBN:{ISBN}"
        return httpx.Response(200, json=OPENLIBRARY_BOOK)
    if request.url.path == "/search.json":
        return httpx.Response(200, json={"docs": [{"key": "/works/OL893415W", "title": "Dune",
                                                    "author_name": ["Frank Herbert"], "first_publish_year": 1965,
                                                    "isbn": [ISBN], "cover_i": 12345}]})
    return httpx.Response(404, json={})


def _google_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/books/v1/volumes":
        assert request.url.params["q"] == f"isbn:{ISBN}"
        return httpx.Response(200, json=GOOGLE_VOLUMES)
    return httpx.Response(404, json={})


def _failing_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, text="upstream down")


def _write_config(data: dict) -> None:
    mp.plugin_dir().mkdir(parents=True, exist_ok=True)
    (mp.plugin_dir() / mp.CONFIG_FILE).write_text(json.dumps(data))


def _registry(handlers: dict | None = None) -> mp.PluginRegistry:
    """Built-in sources only, each answering through its MockTransport."""
    reg = mp.PluginRegistry()
    handlers = handlers or {}
    for cls in mp.BUILTIN_SOURCES:
        source = reg.register(cls)
        source.transport = httpx.MockTransport(handlers.get(source.name, _failing_handler))
    return reg


GOOD_PLUGIN = '''
from app.services.metadata_plugins import MetadataSource, metadata_record

class KnownSource(MetadataSource):
    name = "known"
    default_priority = 5

    def search(self, query):
        return [metadata_record(self.name, title="Known Title", authors=["Known Author"], source_id="known-1")]

    def get_details(self, identifier):
        if identifier in ("known-1", "isbn:9780441013593"):
            return metadata_record(self.name, title="Known Title", authors=["Known Author"],
                                   description="From the test plugin.", source_id="known-1")
        return None

METADATA_SOURCES = [KnownSource]
'''

DUCK_PLUGIN = '''
class Duck:
    name = "duck"
    def search(self, query):
        return [{"title": query, "source": "duck"}]
    def get_details(self, identifier):
        return {"title": "Duck " + identifier, "source": "duck"}

METADATA_SOURCES = [Duck()]
'''

MISSING_METHOD_PLUGIN = '''
class HalfSource:
    name = "half"
    def search(self, query):
        return []

METADATA_SOURCES = [HalfSource]
'''


# ---------- registry and loading ----------

def test_plugin_with_known_result_is_loaded_and_invoked(tmp_path):
    (tmp_path / "known.py").write_text(GOOD_PLUGIN)
    reg = mp.PluginRegistry()
    assert reg.load_directory(tmp_path) == ["known"]
    source = reg.sources["known"]
    assert reg.origins["known"] == str(tmp_path / "known.py")
    candidates = source.search("anything")
    assert candidates[0]["title"] == "Known Title" and candidates[0]["source_id"] == "known-1"
    details = source.get_details(candidates[0]["source_id"])
    assert details["description"] == "From the test plugin."
    assert reg.errors == []


def test_duck_typed_plugin_instance_is_accepted(tmp_path):
    (tmp_path / "duck.py").write_text(DUCK_PLUGIN)
    reg = mp.PluginRegistry()
    assert reg.load_directory(tmp_path) == ["duck"]
    assert reg.sources["duck"].get_details("x") == {"title": "Duck x", "source": "duck"}


def test_plugin_missing_interface_method_is_rejected_with_clear_error(tmp_path, caplog):
    (tmp_path / "half.py").write_text(MISSING_METHOD_PLUGIN)
    reg = mp.PluginRegistry()
    with caplog.at_level(logging.ERROR, logger=mp.__name__):
        assert reg.load_directory(tmp_path) == []
    assert "half" not in reg.sources
    [err] = reg.errors
    assert err["error"] == f"metadata plugin 'HalfSource' from {tmp_path / 'half.py'} is missing required method(s): get_details"
    assert "missing required method(s): get_details" in caplog.text


def test_abstract_subclass_missing_method_is_rejected():
    class NoDetails(mp.MetadataSource):
        name = "nodetails"

        def search(self, query):
            return []

    with pytest.raises(mp.PluginError, match="missing required method\\(s\\): get_details"):
        mp.PluginRegistry().register(NoDetails)


def test_plugin_without_name_or_duplicate_name_is_rejected():
    reg = mp.PluginRegistry()

    class Nameless:
        def search(self, q):
            return []

        def get_details(self, i):
            return None

    with pytest.raises(mp.PluginError, match="has no 'name'"):
        reg.register(Nameless)
    reg.register(mp.OpenLibrarySource)
    with pytest.raises(mp.PluginError, match="duplicates"):
        reg.register(mp.OpenLibrarySource, "elsewhere.py")


def test_load_failures_are_logged_and_do_not_stop_loading(tmp_path, caplog):
    (tmp_path / "a_broken.py").write_text("raise RuntimeError('boom at import')\n")
    (tmp_path / "b_syntax.py").write_text("def nope(:\n")
    (tmp_path / "c_empty.py").write_text("X = 1\n")
    (tmp_path / "d_half.py").write_text(MISSING_METHOD_PLUGIN)
    (tmp_path / "e_known.py").write_text(GOOD_PLUGIN)
    with caplog.at_level(logging.ERROR, logger=mp.__name__):
        reg = mp.load_plugins(tmp_path)
    assert set(reg.sources) == {"openlibrary", "googlebooks", "known"}
    errors = " | ".join(e["error"] for e in reg.errors)
    assert "a_broken.py failed to load: RuntimeError: boom at import" in errors
    assert "b_syntax.py failed to load: SyntaxError" in errors
    assert "c_empty.py defines no METADATA_SOURCES" in errors
    assert "missing required method(s): get_details" in errors
    assert len(reg.errors) == 4
    assert "boom at import" in caplog.text
    assert mp.get_registry() is reg


def test_missing_plugin_directory_loads_only_builtins(tmp_path):
    reg = mp.load_plugins(tmp_path / "does-not-exist")
    assert set(reg.sources) == {"openlibrary", "googlebooks"} and reg.errors == []


def test_app_starts_with_a_broken_plugin_in_the_plugin_dir():
    mp.plugin_dir().mkdir(parents=True, exist_ok=True)
    (mp.plugin_dir() / "broken.py").write_text("import does_not_exist_anywhere\n")
    (mp.plugin_dir() / "known.py").write_text(GOOD_PLUGIN)
    with TestClient(app) as client:
        body = client.get("/api/v1/admin/metadata-sources").json()
    names = [s["name"] for s in body["sources"]]
    assert names == ["known", "openlibrary", "googlebooks"]   # priority order: 5, 10, 20
    assert any("broken.py failed to load: ModuleNotFoundError" in e["error"] for e in body["errors"])


def test_plugin_dir_defaults_to_data_dir(monkeypatch, tmp_path):
    from app.config import settings
    assert mp.plugin_dir() == settings.data_dir / "plugins"
    object.__setattr__(settings, "plugin_dir", tmp_path)
    try:
        assert mp.plugin_dir() == tmp_path
    finally:
        object.__setattr__(settings, "plugin_dir", None)


# ---------- built-in sources ----------

def test_openlibrary_returns_valid_metadata_for_known_isbn():
    source = mp.OpenLibrarySource()
    source.transport = httpx.MockTransport(_openlibrary_handler)
    details = source.get_details(f"isbn:{ISBN}")
    assert details["source"] == "openlibrary"
    assert details["title"] == "Dune"
    assert details["authors"] == ["Frank Herbert"]
    assert details["publisher"] == "Ace Books"
    assert details["page_count"] == 528
    assert details["cover_url"] == "https://covers.openlibrary.org/b/id/12345-L.jpg"
    assert {"namespace": "isbn", "value": ISBN} in details["identifiers"]
    assert {"namespace": "openlibrary_work", "value": "OL893415W"} in details["identifiers"]
    # A bare, hyphenated ISBN is accepted too, and search maps results to candidates.
    assert source.get_details("978-0-441-01359-3")["title"] == "Dune"
    [candidate] = source.search(ISBN)
    assert candidate["title"] == "Dune" and candidate["source_id"] == "OL893415W"


def test_openlibrary_unknown_isbn_is_none():
    source = mp.OpenLibrarySource()
    source.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    assert source.get_details("isbn:9780000000002") is None


def test_googlebooks_returns_valid_metadata_for_known_isbn():
    source = mp.GoogleBooksSource()
    source.transport = httpx.MockTransport(_google_handler)
    details = source.get_details(f"isbn:{ISBN}")
    assert details["source"] == "googlebooks"
    assert details["title"] == "Dune"
    assert details["authors"] == ["Frank Herbert"]
    assert details["publication_date"] == "2005-08-02"
    assert details["description"].startswith("Set on the desert planet Arrakis")
    assert details["language"] == "en"
    assert details["cover_url"].startswith("https://books.google.com/")
    assert {"namespace": "isbn", "value": ISBN} in details["identifiers"]
    assert details["source_id"] == "B1hSG45JCX4C"


def test_googlebooks_sends_configured_api_key():
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        return httpx.Response(200, json=GOOGLE_VOLUMES)

    reg = mp.PluginRegistry()
    source = reg.register(mp.GoogleBooksSource)
    source.transport = httpx.MockTransport(handler)
    _write_config({"sources": {"googlebooks": {"api_key": "test-key-123"}}})
    reg.configured()
    source.search("dune")
    assert seen["key"] == "test-key-123"


# ---------- per-source configuration ----------

def test_per_source_config_enabled_priority_and_rate_limit():
    _write_config({"sources": {"openlibrary": {"enabled": False},
                               "googlebooks": {"priority": 1, "rate_limit_per_minute": 30, "api_key": "k"}}})
    reg = _registry()
    assert [s.name for s in reg.configured()] == ["googlebooks"]
    cfg = reg.sources["googlebooks"].config
    assert (cfg.priority, cfg.rate_limit_per_minute, cfg.api_key, cfg.enabled) == (1, 30.0, "k", True)
    described = {s["name"]: s for s in reg.describe()["sources"]}
    assert described["openlibrary"]["enabled"] is False
    assert described["googlebooks"]["api_key_set"] is True and "api_key" not in described["googlebooks"]


def test_default_priority_puts_openlibrary_first():
    assert [s.name for s in _registry().configured()] == ["openlibrary", "googlebooks"]


def test_malformed_config_falls_back_to_defaults():
    mp.plugin_dir().mkdir(parents=True, exist_ok=True)
    (mp.plugin_dir() / mp.CONFIG_FILE).write_text("{not json")
    assert [s.name for s in _registry().configured()] == ["openlibrary", "googlebooks"]


def test_rate_limit_spaces_calls(monkeypatch):
    clock = {"t": 100.0}
    slept = []
    monkeypatch.setattr(mp, "_now", lambda: clock["t"])
    monkeypatch.setattr(mp, "_sleep", lambda s: (slept.append(s), clock.__setitem__("t", clock["t"] + s)))
    _write_config({"sources": {"googlebooks": {"rate_limit_per_minute": 60}}})
    reg = _registry({"googlebooks": _google_handler})
    [_, source] = reg.configured()
    reg.call(source, "get_details", f"isbn:{ISBN}")
    reg.call(source, "get_details", f"isbn:{ISBN}")
    assert slept == [pytest.approx(1.0)]


# ---------- enrichment pipeline ----------

def test_enrichment_tries_sources_in_priority_order_and_merges():
    reg = _registry({"openlibrary": _openlibrary_handler, "googlebooks": _google_handler})
    result = mp.enrich(isbn=ISBN, registry=reg)
    assert result.ok and result.error is None
    assert [a["source"] for a in result.attempts] == ["openlibrary", "googlebooks"]
    md = result.metadata
    assert md["publisher"] == "Ace Books" and result.field_sources["publisher"] == "openlibrary"
    # Open Library has no description for this edition; Google Books fills the gap.
    assert md["description"].startswith("Set on the desert planet") and result.field_sources["description"] == "googlebooks"
    assert {"namespace": "googlebooks", "value": "B1hSG45JCX4C"} in md["identifiers"]
    assert md["sources"] == ["openlibrary", "googlebooks"]


def test_enrichment_respects_configured_priority():
    _write_config({"sources": {"googlebooks": {"priority": 1}}})
    reg = _registry({"openlibrary": _openlibrary_handler, "googlebooks": _google_handler})
    result = mp.enrich(isbn=ISBN, registry=reg)
    assert [a["source"] for a in result.attempts] == ["googlebooks", "openlibrary"]
    assert result.field_sources["publisher"] == "googlebooks" and result.metadata["publisher"] == "Penguin"


def test_enrichment_continues_past_a_failing_source():
    reg = _registry({"googlebooks": _google_handler})   # openlibrary answers 503
    result = mp.enrich(isbn=ISBN, registry=reg)
    assert result.ok
    assert result.attempts[0]["source"] == "openlibrary" and result.attempts[0]["status"] == "error"
    assert result.metadata["title"] == "Dune" and result.field_sources["title"] == "googlebooks"


def test_enrichment_reports_error_when_all_sources_fail():
    class Exploding:
        name = "exploding"

        def search(self, q):
            raise RuntimeError("search exploded")

        def get_details(self, i):
            raise RuntimeError("details exploded")

    reg = _registry()                                  # both built-ins answer 503
    reg.register(Exploding())
    result = mp.enrich(isbn=ISBN, title="Dune", registry=reg)
    assert result.ok is False
    assert result.metadata == {}
    assert result.error.startswith("all metadata sources failed: ")
    assert "openlibrary: HTTPStatusError" in result.error
    assert "googlebooks: HTTPStatusError" in result.error
    assert "exploding: RuntimeError: details exploded" in result.error
    assert [a["status"] for a in result.attempts] == ["error", "error", "error"]


def test_enrichment_with_no_enabled_sources_reports_error():
    _write_config({"sources": {"openlibrary": {"enabled": False}, "googlebooks": {"enabled": False}}})
    result = mp.enrich(isbn=ISBN, registry=_registry())
    assert result.ok is False and result.error == "no metadata sources are enabled"


def test_enrichment_by_title_uses_search_then_details(tmp_path):
    (tmp_path / "known.py").write_text(GOOD_PLUGIN)
    reg = mp.PluginRegistry()
    reg.load_directory(tmp_path)
    result = mp.enrich(title="Known Title", authors=["Known Author"], registry=reg)
    assert result.ok and result.metadata["description"] == "From the test plugin."


def _seed_work(title="Dune", isbn=ISBN):
    wid, cid, t = db.uid(), db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,metadata_status,added_at,updated_at) VALUES (?,?,?,'resolved',?,?)", (wid, title, title, t, t))
        c.execute("INSERT INTO contributors(id,name,sort_name,created_at,updated_at) VALUES (?,?,?,?,?)", (cid, "Frank Herbert", "Herbert, Frank", t, t))
        c.execute("INSERT INTO work_contributors(work_id,contributor_id,role,ord) VALUES (?,?,'author',0)", (wid, cid))
        c.execute("INSERT INTO identifiers(entity_type,entity_id,namespace,value,source,verified,confidence) VALUES ('work',?,'isbn13',?,'test',1,1)", (wid, isbn))
    return wid


def test_enrich_work_fills_empty_fields_and_records_evidence():
    wid = _seed_work()
    with db.tx() as c:
        c.execute("UPDATE works SET primary_language='fr' WHERE id=?", (wid,))
    reg = _registry({"openlibrary": _openlibrary_handler, "googlebooks": _google_handler})
    out = mp.enrich_work(wid, registry=reg)
    assert out["ok"] is True
    assert set(out["applied"]) == {"description", "first_publish_date", "cover_url"}
    work = db.one("SELECT * FROM works WHERE id=?", (wid,))
    assert work["description"].startswith("Set on the desert planet")
    assert work["first_publish_date"] == "2005"
    assert work["primary_language"] == "fr"           # an existing value is never overwritten
    obs = db.all("SELECT field_name,value,source,is_current FROM metadata_observations WHERE entity_id=?", (wid,))
    by_field = {o["field_name"]: o for o in obs}
    assert by_field["description"]["source"] == "plugin:googlebooks" and by_field["description"]["is_current"] == 1
    assert by_field["primary_language"]["value"] == "en" and by_field["primary_language"]["is_current"] == 0


def test_manual_enrich_route_and_all_sources_failing(monkeypatch):
    wid = _seed_work()
    monkeypatch.setattr(mp, "_registry", _registry())    # both sources answer 503
    client = TestClient(app)
    r = client.post(f"/api/v1/library/{wid}/enrich")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and body["error"].startswith("all metadata sources failed")
    assert body["applied"] == []
    hist = db.one("SELECT event_type FROM history WHERE work_id=? ORDER BY created_at DESC LIMIT 1", (wid,))
    assert hist["event_type"] == "metadata.enrich_failed"

    monkeypatch.setattr(mp, "_registry", _registry({"openlibrary": _openlibrary_handler, "googlebooks": _google_handler}))
    body = client.post(f"/api/v1/library/{wid}/enrich").json()
    assert body["ok"] is True and "description" in body["applied"]
    assert client.post("/api/v1/library/no-such-work/enrich").status_code == 404


def test_enrich_after_import_is_off_by_default_and_runs_when_configured(monkeypatch):
    wid = _seed_work()
    monkeypatch.setattr(mp, "_registry", _registry({"openlibrary": _openlibrary_handler, "googlebooks": _google_handler}))
    assert mp.enrich_after_import(wid) is None
    assert db.one("SELECT description FROM works WHERE id=?", (wid,))["description"] is None
    _write_config({"enrich_on_import": True})
    assert mp.enrich_after_import(wid)["ok"] is True
    assert db.one("SELECT description FROM works WHERE id=?", (wid,))["description"]


def test_enrich_after_import_never_raises(monkeypatch):
    _write_config({"enrich_on_import": True})
    monkeypatch.setattr(mp, "enrich_work", lambda wid: (_ for _ in ()).throw(RuntimeError("db gone")))
    assert mp.enrich_after_import("w1") is None


def test_importing_a_download_triggers_enrichment_when_configured(tmp_path, monkeypatch):
    from test_import_idempotent import _download, prepare_import
    from app.services import importer
    calls = []
    monkeypatch.setattr(mp, "enrich_work", lambda wid, **kw: calls.append(wid) or {"ok": True})
    did, work_id, _ = _download()
    prepare_import(tmp_path, did, ["a.m4b"])
    importer.import_download(did)
    assert calls == []                                   # enrich_on_import is off by default
    _write_config({"enrich_on_import": True})
    did2, work_id2, _ = _download(title="Second Book")
    prepare_import(tmp_path, did2, ["b.m4b"])
    importer.import_download(did2)
    assert calls == [work_id2]
