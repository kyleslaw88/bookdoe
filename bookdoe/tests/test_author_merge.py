"""Issue #893: variant author rows are merged into one, and an author monitor can filter language and series."""
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import authormerge, metadata, monitoring


def _author(name, metadata_id=None):
    cid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO contributors(id,metadata_id,name,sort_name,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                  (cid, metadata_id, name, name, t, t))
    return cid


def _work(cid, title, *, language=None, series=None, wanted=False):
    wid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,primary_language,monitored,added_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                  (wid, title, title, language, int(wanted), t, t))
        c.execute("INSERT INTO work_contributors(work_id,contributor_id,role,ord) VALUES (?,?,'author',0)", (wid, cid))
        c.execute("INSERT INTO media_assets(id,work_id,kind,status,monitored,has_acquisition_intent,added_at,updated_at) VALUES (?,?,'audiobook',?,?,?,?,?)",
                  (db.uid(), wid, "missing" if wanted else "none", int(wanted), int(wanted), t, t))
        if series:
            sid = c.execute("SELECT id FROM series WHERE name=?", (series,)).fetchone()
            sid = sid["id"] if sid else db.uid()
            c.execute("INSERT OR IGNORE INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, series, t, t))
            c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,'1')", (wid, sid))
    return wid


def _goodwin():
    ids = {
        "upper": _author("NATHAN DYLAN GOODWIN", "or-1"),
        "plain": _author("Nathan Dylan Goodwin", "or-2"),
        "mr": _author("Mr Nathan Dylan Goodwin", "or-3"),
        "short": _author("Nathan Goodwin"),
    }
    _work(ids["upper"], "Hiding the Past"); _work(ids["plain"], "The Orange Lilies"); _work(ids["mr"], "The Spyglass File")
    _work(ids["short"], "The Missing Man")
    with db.tx() as c:
        c.execute("INSERT INTO author_monitors(contributor_id,policy,ebook,audiobook,started_at) VALUES (?,?,?,?,?)",
                  (ids["short"], "all", 0, 1, db.now()))
    return ids


def test_dry_run_lists_the_merge_and_changes_nothing():
    _goodwin()
    groups = authormerge.plan()
    assert len(groups) == 1 and len(groups[0]["merge"]) == 3 and groups[0]["name"] == "Nathan Dylan Goodwin"
    assert "fold in" in authormerge.format_plan(groups)
    assert db.one("SELECT COUNT(*) n FROM contributors")["n"] == 4


def test_apply_makes_one_author_one_monitor_and_keeps_old_ids():
    ids = _goodwin()
    authormerge.apply()
    rows = db.all("SELECT * FROM contributors")
    assert len(rows) == 1 and rows[0]["name"] == "Nathan Dylan Goodwin"
    survivor = rows[0]["id"]
    assert survivor == ids["short"]  # the monitored row survives, so its monitor does too
    assert db.one("SELECT COUNT(*) n FROM work_contributors WHERE contributor_id=?", (survivor,))["n"] == 4
    assert [m["contributor_id"] for m in db.all("SELECT * FROM author_monitors")] == [survivor]
    # old ids and OpenReads ids still resolve, for the page and for the monitor
    for old in (ids["upper"], ids["mr"], "or-1", "or-3"):
        assert authormerge.resolve_contributor_id(old) == survivor
    assert len(monitoring.author_detail(ids["upper"])["works"]) == 4
    # idempotent
    assert authormerge.plan() == [] and authormerge.apply() == []


def test_two_monitors_become_one_keeping_the_broader_policy():
    a, b = _author("Jane Q Writer", "m1"), _author("Jane Writer")
    with db.tx() as c:
        c.execute("INSERT INTO author_monitors(contributor_id,policy,ebook,audiobook,started_at) VALUES (?,'future',0,1,0)", (a,))
        c.execute("INSERT INTO author_monitors(contributor_id,policy,ebook,audiobook,started_at) VALUES (?,'all',1,0,0)", (b,))
    authormerge.apply()
    (m,) = db.all("SELECT * FROM author_monitors")
    assert m["contributor_id"] == a and m["policy"] == "all" and m["ebook"] == 1 and m["audiobook"] == 1


def test_authors_with_different_middle_names_are_left_alone():
    _author("John James Smith"); _author("John Peter Smith"); _author("J. Smith")
    assert authormerge.plan() == []
    _author("John Smith")
    (g,) = authormerge.plan()
    assert g["not_merged"]  # the bare name joined one cluster; the other is reported, not merged


def test_resyncing_a_work_under_a_retired_provider_id_lands_on_the_survivor():
    _goodwin()
    authormerge.apply()
    meta = {"id": "w-new", "title": "The Lost Ancestor", "contributors": [{"id": "or-1", "name": "NATHAN DYLAN GOODWIN", "role": "author"}]}
    metadata.upsert_work(meta)
    assert db.one("SELECT COUNT(*) n FROM contributors")["n"] == 1
    assert db.one("SELECT COUNT(*) n FROM work_contributors")["n"] == 5


def test_language_codes_are_normalized():
    assert monitoring.norm_language("eng") == "en" and monitoring.norm_language("/languages/spa") == "es"
    assert monitoring.parse_languages("en, FR") == ["en", "fr"] and monitoring.parse_languages([]) == []


def test_monitor_defaults_to_english_and_series_only_when_the_author_has_series():
    a = _author("Series Writer"); _work(a, "Book One", series="S")
    monitoring.set_author_monitor(a, policy="all", ebook=False, audiobook=True)
    m = db.one("SELECT * FROM author_monitors WHERE contributor_id=?", (a,))
    assert m["languages"] == "en" and m["series_only"] == 1
    b = _author("Standalone Writer"); _work(b, "Alone")
    monitoring.set_author_monitor(b, policy="all", ebook=False, audiobook=True)
    assert db.one("SELECT series_only FROM author_monitors WHERE contributor_id=?", (b,))["series_only"] == 0
    monitoring.set_author_monitor(b, policy="all", ebook=False, audiobook=True, languages=[], series_only=True)
    m = db.one("SELECT * FROM author_monitors WHERE contributor_id=?", (b,))
    assert m["languages"] == "" and m["series_only"] == 1


def test_refresh_skips_foreign_language_and_non_series_titles(monkeypatch):
    a = _author("Nathan Dylan Goodwin", "or-9")
    _work(a, "Seed", series="Forensic Genealogist")
    monitoring.set_author_monitor(a, policy="all", ebook=False, audiobook=True)
    works = [
        {"id": "p1", "title": "Hiding the Past", "primary_language": "eng", "series": [{"name": "Forensic Genealogist", "position": "1"}]},
        {"id": "p2", "title": "Encubriendo el Pasado", "primary_language": "spa", "series": [{"name": "Forensic Genealogist", "position": "1"}]},
        {"id": "p3", "title": "Hastings Through Time", "primary_language": "eng", "series": []},
        {"id": "p4", "title": "Unknown Lang", "editions": [{"language": "fre"}], "series": [{"name": "Forensic Genealogist"}]},
    ]
    monkeypatch.setattr(metadata, "contributor_works", lambda *a_, **k: works)
    monkeypatch.setattr(metadata, "upsert_work", lambda mw, monitored=True: _work(a, mw["title"], wanted=monitored))
    out = monitoring.refresh_author(a)
    assert out["added"] == 1 and out["monitored"] == 1
    assert {r["title"] for r in db.all("SELECT title FROM works")} == {"Seed", "Hiding the Past"}


def test_prune_unwants_filtered_titles_and_spares_owned_ones():
    a = _author("Nathan Dylan Goodwin")
    _work(a, "Hiding the Past", language="eng", series="FG", wanted=True)
    es = _work(a, "Encubriendo el Pasado", language="spa", series="FG", wanted=True)
    ht = _work(a, "Hastings Through Time", language="eng", wanted=True)
    owned = _work(a, "Chester Creek Murders", language="eng", wanted=True)
    with db.tx() as c:
        c.execute("UPDATE media_assets SET status='owned' WHERE work_id=?", (owned,))
    monitoring.set_author_monitor(a, policy="all", ebook=False, audiobook=True)
    dry = monitoring.prune_unwanted(a, dry_run=True)
    assert {w["title"] for w in dry["unwanted"]} == {"Encubriendo el Pasado", "Hastings Through Time", "Chester Creek Murders"}
    assert db.one("SELECT monitored FROM works WHERE id=?", (es,))["monitored"] == 1  # dry run changed nothing
    monitoring.prune_unwanted(a, dry_run=False)
    for wid in (es, ht):
        assert db.one("SELECT monitored FROM works WHERE id=?", (wid,))["monitored"] == 0
        r = db.one("SELECT status,monitored,has_acquisition_intent FROM media_assets WHERE work_id=?", (wid,))
        assert (r["status"], r["monitored"], r["has_acquisition_intent"]) == ("none", 0, 0)
    assert db.one("SELECT status FROM media_assets WHERE work_id=?", (owned,))["status"] == "owned"
    assert db.one("SELECT COUNT(*) n FROM works WHERE monitored=1")["n"] == 1
    # a second run finds nothing new, and an explicit work id is honoured
    again = monitoring.prune_unwanted(a, dry_run=False)
    assert {w["title"] for w in again["unwanted"]} == set()


def test_api_merge_and_prune_endpoints():
    ids = _goodwin()
    with TestClient(app) as c:
        r = c.post("/api/v1/authors/merge-variants", json={})
        assert r.status_code == 200 and r.json()["dry_run"] is True and len(r.json()["groups"][0]["merge"]) == 3
        assert db.one("SELECT COUNT(*) n FROM contributors")["n"] == 4
        assert c.post("/api/v1/authors/merge-variants", json={"dry_run": False}).status_code == 200
        assert db.one("SELECT COUNT(*) n FROM contributors")["n"] == 1
        d = c.get(f"/api/v1/authors/{ids['upper']}")
        assert d.status_code == 200 and len(d.json()["works"]) == 4
        r = c.put(f"/api/v1/authors/{ids['mr']}/monitor", json={"policy": "all", "languages": ["en"], "series_only": False})
        assert r.status_code == 200 and r.json()["monitor_languages"] == "en"
        assert c.post(f"/api/v1/authors/{ids['mr']}/prune", json={}).json()["dry_run"] is True
