"""Variant author records merge by normalized name; Hardcover is the primary source for
series and bibliography gaps, Open Library the fallback."""
import aliases
import db
import hardcover as hc
import openlibrary as ol
import resources as res
import v2
import v2db


def setup_store(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "hc.db"))
    monkeypatch.setattr(aliases, "_runtime", {})
    db.init_db()
    v2db.init_db()


def test_normalize_name_folds_case_and_honorifics():
    names = ["Nathan Dylan Goodwin", "NATHAN DYLAN GOODWIN", "Mr Nathan Dylan Goodwin", "Dr. Nathan  Dylan Goodwin"]
    assert {aliases.normalize_name(n) for n in names} == {"nathan dylan goodwin"}
    assert aliases.normalize_name("Mr Smith") == "smith"


def test_author_search_merges_variant_records_and_unions_their_works(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(ol, "search_authors", lambda q, limit=10: [
        {"key": "/authors/OL1A", "name": "Nathan Dylan Goodwin", "work_count": 11},
        {"key": "/authors/OL2A", "name": "NATHAN DYLAN GOODWIN", "work_count": 1},
        {"key": "/authors/OL3A", "name": "Mr Nathan Dylan Goodwin", "work_count": 1},
    ])
    out = v2.search_contributors(q="goodwin", limit=10, _=None)
    assert len(out["items"]) == 1
    assert aliases.canonical_key("OL2A") == aliases.canonical_key("OL3A") == "OL1A"
    listing = {"OL1A": [{"ol_key": "OL10W", "title": "The Orange Lilies"}], "OL3A": [{"ol_key": "OL11W", "title": "The Missing Man"}], "OL2A": []}
    monkeypatch.setattr(ol, "get_author_works", lambda key, limit=200: listing[key])
    monkeypatch.setattr(ol, "get_author_work_languages", lambda key: {})
    aid = db.get_or_create_author("OL3A")  # an id stored under a variant resolves to the canonical author
    res.ensure_author_works(aid, force=True)
    titles = {w["title"] for w in db.works_for_author(db.get_or_create_author("OL1A"))}
    assert titles == {"The Orange Lilies", "The Missing Man"}


def test_aliases_survive_restart(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    assert db.register_author_alias("OL2A", "OL1A")
    aliases._runtime.clear()
    db.init_db()
    assert aliases.canonical_key("OL2A") == "OL1A"


def hardcover_books():
    fl = [{"name": "Forensic Genealogist (Morton Farrier)", "position": "{}"}]
    def b(i, title, pos=None):
        return {"id": i, "title": title, "year": 2015, "authors": ["Nathan Dylan Goodwin"],
                "series": [{"name": "The Forensic Genealogist (Morton Farrier)", "position": pos}] if pos else []}
    return [b(1, "Hiding the Past", "1"), b(2, "The Lost Ancestor", "2"), b(3, "The Spyglass File", "3"), b(4, "The America Ledger", "5")]


def test_hardcover_fills_series_positions_and_bibliography_gaps(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "ENABLED", True)
    monkeypatch.setattr(hc, "author_books", lambda name: hardcover_books())
    aid = db.get_or_create_author("OL1A", "Nathan Dylan Goodwin")
    for key, title in (("OL10W", "Hiding the Past"), ("OL11W", "The Lost Ancestor")):
        db.link_work_author(db.get_or_create_work(key, title), aid)
    res._merge_hardcover_books(aid, "Nathan Dylan Goodwin")
    works = {w["title"]: w for w in db.works_for_author(aid)}
    assert set(works) == {"Hiding the Past", "The Lost Ancestor", "The Spyglass File", "The America Ledger"}
    assert works["Hiding the Past"]["ol_key"] == "OL10W"  # matched by title, keeps its Open Library key
    assert works["The Spyglass File"]["ol_key"] == "HC3"
    with db.get_conn() as conn:
        rows = {r["title"]: (r["name"], r["position"], r["source"]) for r in conn.execute(
            "SELECT w.title,s.name,ws.position,ws.source FROM work_series ws JOIN works w ON w.id=ws.work_id JOIN series s ON s.id=ws.series_id")}
    assert rows["Hiding the Past"][1:] == ("1", "hardcover")
    assert rows["The Lost Ancestor"][1] == "2"


def test_hardcover_position_replaces_open_library_but_not_the_other_way(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    wid, sid = db.get_or_create_work("OL1W", "Book"), db.get_or_create_series("Some Series")
    db.link_work_series(wid, sid, "9", source="openlibrary")
    db.link_work_series(wid, sid, "2", source="hardcover")
    db.link_work_series(wid, sid, "7", source="openlibrary")
    with db.get_conn() as conn:
        assert conn.execute("SELECT position FROM work_series").fetchone()["position"] == "2"


def test_series_search_uses_hardcover_first_then_open_library(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "ENABLED", True)
    monkeypatch.setattr(hc, "search_series", lambda q, limit=10: [{"name": "The Forensic Genealogist (Morton Farrier)", "works": [
        {"id": 1, "title": "Hiding the Past", "position": "1", "authors": []}, {"id": 2, "title": "The Lost Ancestor", "position": "2", "authors": []}]}])
    seen = []
    monkeypatch.setattr(ol, "search_series", lambda q, limit=10: seen.append(limit) or [])
    out = v2.search_series(q="Morton Farrier", limit=5, _=None)
    assert out["items"][0]["work_count"] == 2
    assert seen == [4]  # Open Library only tops up
    detail = v2.get_series(out["items"][0]["id"], _=None)
    assert [(w["title"], w["position"]) for w in detail["works"]] == [("Hiding the Past", "1"), ("The Lost Ancestor", "2")]


def test_hardcover_off_changes_nothing(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "ENABLED", False)
    assert hc.author_books("Anyone") == [] and hc.search_series("x") == []
    assert ol.get_work("HC3") is None and ol.get_work_editions("HC3") == []


def test_author_books_searches_authors_then_books_by_id(monkeypatch):
    monkeypatch.setattr(hc, "ENABLED", True)
    book = {"id": 9, "title": "T", "release_year": 2020, "contributions": [], "book_series": [{"position": 1.0, "series": {"id": 1, "name": "S"}}]}
    omnibus = {**book, "id": 11, "title": "S: A / B / C"}
    calls = []

    def fake(gql, variables):
        calls.append(variables)
        if "query_type" in gql:
            return {"search": {"results": {"hits": [{"document": {"id": "5", "name": "Nathan Dylan Goodwin"}},
                                                    {"document": {"id": "6", "name": "Nathan Goodwin"}},
                                                    {"document": {"id": "7", "name": "Mr Nathan Dylan Goodwin"}}]}}}
        return {"books": [book, omnibus, {**book, "id": 9}]}
    monkeypatch.setattr(hc, "_query", fake)
    out = hc.author_books("NATHAN DYLAN GOODWIN")
    assert calls[1] == {"ids": [5, 7]}
    assert [b["id"] for b in out] == [9]
    assert out[0]["series"] == [{"name": "S", "position": "1"}]


def test_search_series_by_id_skips_omnibus(monkeypatch):
    monkeypatch.setattr(hc, "ENABLED", True)

    def fake(gql, variables):
        if "query_type" in gql:
            return {"search": {"results": {"hits": [{"document": {"id": "18835"}}]}}}
        bk = lambda i, t: {"position": 1, "book": {"id": i, "title": t, "contributions": [{"author": {"name": "A"}}]}}
        return {"series": [{"id": 18835, "name": "The Forensic Genealogist", "book_series": [bk(1, "Hiding the Past"), bk(2, "X / Y")]}]}
    monkeypatch.setattr(hc, "_query", fake)
    out = hc.search_series("Forensic Genealogist")
    assert [w["title"] for w in out[0]["works"]] == ["Hiding the Past"]


def _search_store(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "ENABLED", True)
    monkeypatch.setattr(hc, "search_books", lambda q, limit=10: [
        {"id": 777, "title": "Last Ride", "year": 2025, "authors": ["Craig Alanson"]}])
    monkeypatch.setattr(ol, "search", lambda q, limit=20, offset=0: [])


def test_title_and_author_words_in_any_order_find_hardcover_only_book(tmp_path, monkeypatch):
    _search_store(tmp_path, monkeypatch)
    for q in ("Last Ride Craig Alanson", "Craig Alanson Last Ride"):
        out = v2.search(q=q, limit=20, offset=0, _=None)
        assert [(i["title"], [c["name"] for c in i["contributors"]]) for i in out["items"]] == [("Last Ride", ["Craig Alanson"])]


def test_search_survives_open_library_failure_when_hardcover_has_it(tmp_path, monkeypatch):
    _search_store(tmp_path, monkeypatch)
    def boom(q, limit=20, offset=0):
        raise RuntimeError("down")
    monkeypatch.setattr(ol, "search", boom)
    out = v2.search(q="Last Ride Craig Alanson", limit=20, offset=0, _=None)
    assert [i["title"] for i in out["items"]] == ["Last Ride"]


def test_cached_work_is_found_by_title_and_author_words(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "ENABLED", False)
    wid = db.get_or_create_work("OL9W", "Last Ride")
    db.link_work_author(wid, db.get_or_create_author("OL9A", "Craig Alanson"))
    v2db.sync_work(wid)
    assert [i["title"] for i in v2db.search_local("Craig Alanson Last Ride")] == ["Last Ride"]
    assert v2db.search_local("Last Ride Someone Else") == []


def test_hardcover_not_asked_when_results_already_cover_the_query(tmp_path, monkeypatch):
    _search_store(tmp_path, monkeypatch)
    def fail(*a, **k):
        raise AssertionError("hardcover queried")
    wid = db.get_or_create_work("OL9W", "Last Ride")
    db.link_work_author(wid, db.get_or_create_author("OL9A", "Craig Alanson"))
    v2db.sync_work(wid)
    monkeypatch.setattr(hc, "search_books", fail)
    out = v2.search(q="Last Ride Craig Alanson", limit=20, offset=0, _=None)
    assert [i["title"] for i in out["items"]] == ["Last Ride"]


def test_search_books_splits_title_and_author_when_the_whole_query_misses(monkeypatch):
    monkeypatch.setattr(hc, "ENABLED", True)
    book = {"id": "1", "title": "Last Ride", "year": 2025, "authors": ["Craig Alanson"]}
    noise = {"id": "2", "title": "Last Ride Home", "year": 2000, "authors": ["Someone"]}
    asked = []

    def once(q, limit):
        asked.append(q)
        return {"Last Ride Craig Alanson": [noise], "Last Ride": [noise, book]}.get(q, [])
    monkeypatch.setattr(hc, "_search_books_once", once)
    assert hc.search_books("Last Ride Craig Alanson") == [book, noise]
    asked.clear()
    assert hc.search_books("Craig Alanson Last Ride")[0] == book


def test_resolve_links_a_hardcover_only_book_for_refresh(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    monkeypatch.setattr(hc, "ENABLED", True)
    monkeypatch.setattr(hc, "search_books", lambda q, limit=10: [
        {"id": 777, "title": "Last Ride", "year": 2025, "authors": ["Craig Alanson"]}])
    monkeypatch.setattr(ol, "search", lambda q, limit=20, offset=0: [])
    out = v2.resolve(v2.ResolveRequest(title="Last Ride", authors=["Craig Alanson"], upstream=True), _=None)
    assert out["method"] == "deterministic"
    assert out["match"]["title"] == "Last Ride"
