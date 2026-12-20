"""Library metadata export and import (#301)."""
import contextlib
import shutil

from fastapi.testclient import TestClient

from app import auth, db
from app.config import settings
from app.main import app
from app.services import portability

COMPARED = ("works", "contributors", "work_contributors", "editions", "series", "series_memberships",
            "identifiers", "media_assets", "media_files", "scan_runs", "scan_candidates")


def _seed(prefix: str = "a", tag: str = "Favourites") -> dict:
    """One work with everything the export covers, in collection ``tag``."""
    t = db.now()
    w, e, c, s, a, tg, run = (f"{prefix}-{x}" for x in ("work", "ed", "con", "ser", "asset", "tag", "run"))
    auth.ensure_anonymous_user()
    with db.tx() as conn:
        conn.execute("INSERT INTO works(id,metadata_id,title,added_at,updated_at) VALUES (?,?,?,?,?)", (w, f"md-{w}", f"Title {prefix}", t, t))
        conn.execute("INSERT INTO contributors(id,name,created_at,updated_at) VALUES (?,?,?,?)", (c, f"Author {prefix}", t, t))
        conn.execute("INSERT INTO work_contributors(work_id,contributor_id) VALUES (?,?)", (w, c))
        conn.execute("INSERT INTO editions(id,work_id,metadata_id,title,created_at,updated_at) VALUES (?,?,?,?,?,?)", (e, w, f"md-{e}", "Ed", t, t))
        conn.execute("UPDATE works SET preferred_ebook_edition_id=? WHERE id=?", (e, w))
        conn.execute("INSERT INTO identifiers(entity_type,entity_id,namespace,value) VALUES ('edition',?,'isbn13',?)", (e, f"978{prefix}"))
        conn.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (s, f"Series {prefix}", t, t))
        conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,'1')", (w, s))
        conn.execute("INSERT OR IGNORE INTO tags(id,name,created_at) VALUES (?,?,?)", (tg, tag, t))
        tag_id = conn.execute("SELECT id FROM tags WHERE name=?", (tag,)).fetchone()[0]
        conn.execute("INSERT INTO work_tags(work_id,tag_id,created_at) VALUES (?,?,?)", (w, tag_id, t))
        conn.execute("INSERT INTO media_assets(id,work_id,edition_id,kind,format,status,added_at,updated_at) VALUES (?,?,?,'ebook','epub','owned',?,?)", (a, w, e, t, t))
        conn.execute("INSERT INTO media_files(id,asset_id,path,size_bytes,discovered_at) VALUES (?,?,?,10,?)", (f"{prefix}-file", a, f"/books/{prefix}.epub", t))
        conn.execute("INSERT INTO scan_runs(id,status,started_at) VALUES (?,'done',?)", (run, t))
        conn.execute("INSERT INTO scan_candidates(id,scan_run_id,path,media_kind,detected_json,match_work_id,match_edition_id,status,created_at)"
                     " VALUES (?,?,?,'ebook','{}',?,?,'matched',?)", (f"{prefix}-cand", run, f"/books/{prefix}.epub", w, e, t))
        conn.execute("INSERT OR REPLACE INTO settings(key,value_json,secret_value,updated_at) VALUES ('test.export','{\"x\":1}','s3cret',?)", (t,))
        conn.execute("INSERT OR REPLACE INTO user_preferences(user_id,prefs_json,updated_at) VALUES ('anonymous','{\"theme\":\"dark\"}',?)", (t,))
    return {"work": w, "tag": tag_id}


def _snapshot() -> dict:
    with contextlib.closing(db.connect()) as conn:
        out = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY {', '.join(portability.TABLES[t]['pk'])}")] for t in COMPARED}
        out["work_tag_names"] = [tuple(r) for r in conn.execute("SELECT wt.work_id,t.name FROM work_tags wt JOIN tags t ON t.id=wt.tag_id ORDER BY 1,2")]
        out["setting"] = conn.execute("SELECT value_json FROM settings WHERE key='test.export'").fetchone()
        out["setting"] = out["setting"] and out["setting"][0]
        out["prefs"] = conn.execute("SELECT prefs_json FROM user_preferences WHERE user_id='anonymous'").fetchone()
        out["prefs"] = out["prefs"] and out["prefs"][0]
    return out


@contextlib.contextmanager
def _fresh_database(migrated_template, tmp_path):
    """Point the app at a second, freshly migrated database for the duration."""
    original = settings.db_path
    target = tmp_path / "fresh.db"
    shutil.copy(migrated_template, target)
    object.__setattr__(settings, "db_path", target)
    try:
        yield
    finally:
        object.__setattr__(settings, "db_path", original)


def test_export_import_roundtrip(migrated_template, tmp_path):
    _seed("a")
    _seed("b", tag="Holiday")
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/export")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    doc = r.json()
    assert doc["schema_version"] == 1 and doc["exported_at"] and doc["scope"] == {"type": "full"}
    assert {"works", "editions", "media_assets", "scan_candidates", "settings", "user_preferences"} <= set(doc["library"])
    assert all("secret_value" not in s for s in doc["library"]["settings"])
    before = _snapshot()

    with _fresh_database(migrated_template, tmp_path):
        auth.ensure_anonymous_user()
        assert _snapshot()["works"] == []
        with TestClient(app) as c:
            r = c.post("/api/v1/admin/import", json=doc)
        assert r.status_code == 200, r.text
        report = r.json()
        assert report["written"] and report["mode"] == "merge"
        assert report["tables"]["works"] == {"create": 2, "update": 0, "skip": 0}
        after = _snapshot()
        assert db.one("SELECT secret_value FROM settings WHERE key='test.export'")["secret_value"] is None
    assert after == before

    # Importing the same file again changes nothing: every record already exists.
    with TestClient(app) as c:
        again = c.post("/api/v1/admin/import", json=doc).json()
    assert again["tables"]["works"] == {"create": 0, "update": 0, "skip": 2}
    assert _snapshot() == before


def test_export_collection_subset():
    a = _seed("a", tag="Favourites")
    _seed("b", tag="Holiday")
    with TestClient(app) as c:
        by_id = c.get("/api/v1/admin/export", params={"collection": a["tag"]}).json()
        by_name = c.get("/api/v1/admin/export", params={"collection": "favourites"}).json()
        works = c.get("/api/v1/admin/export", params={"work_id": "b-work"}).json()
        missing = c.get("/api/v1/admin/export", params={"collection": "nope"})
    lib = by_id["library"]
    assert [w["id"] for w in lib["works"]] == ["a-work"]
    assert by_id["scope"]["type"] == "collection" and by_id["scope"]["collection"]["name"] == "Favourites"
    assert [e["id"] for e in lib["editions"]] == ["a-ed"]
    assert [x["id"] for x in lib["media_assets"]] == ["a-asset"]
    assert [x["id"] for x in lib["contributors"]] == ["a-con"]
    assert [x["name"] for x in lib["tags"]] == ["Favourites"]
    assert [x["id"] for x in lib["scan_candidates"]] == ["a-cand"]
    assert "settings" not in lib and "user_preferences" not in lib
    assert by_name["library"] == lib
    assert [w["id"] for w in works["library"]["works"]] == ["b-work"]
    assert works["scope"]["type"] == "works"
    assert missing.status_code == 404
    # A subset is self-contained: it imports into a library without the rest.
    assert portability.import_library(by_id, "dry_run")["valid"] is True


def test_import_dry_run_reports_changes():
    _seed("a")
    doc = portability.export_library()
    with db.tx() as conn:
        conn.execute("DELETE FROM works WHERE id='a-work'")
    doc["library"]["works"].append({**doc["library"]["works"][0], "id": "new-work", "metadata_id": "md-new"})
    before = _snapshot()
    with TestClient(app) as c:
        r = c.post("/api/v1/admin/import", params={"mode": "dry_run"}, json=doc)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["valid"] is True and rep["written"] is False
    assert rep["tables"]["works"] == {"create": 2, "update": 0, "skip": 0}
    assert rep["tables"]["editions"]["create"] == 1
    assert rep["tables"]["settings"] == {"create": 0, "update": 0, "skip": len(doc["library"]["settings"])}
    assert rep["tables"]["user_preferences"]["skip"] == 1
    assert _snapshot() == before  # nothing written


def test_import_replace_clears_and_replaces():
    _seed("a")
    doc = portability.export_library()
    _seed("b", tag="Holiday")
    doc["library"]["settings"][[s["key"] for s in doc["library"]["settings"]].index("test.export")]["value_json"] = '{"x":2}'
    with TestClient(app) as c:
        r = c.post("/api/v1/admin/import", params={"mode": "replace"}, json=doc)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"]["works"] == 2
    assert [w["id"] for w in db.all("SELECT id FROM works")] == ["a-work"]
    assert db.one("SELECT value_json FROM settings WHERE key='test.export'")["value_json"] == '{"x":2}'
    assert db.one("SELECT secret_value FROM settings WHERE key='test.export'")["secret_value"] == "s3cret"
    assert db.one("SELECT 1 x FROM tags WHERE name='kids' AND kind='system'")  # the access-control tag survives


def test_import_merge_maps_existing_records_by_natural_key():
    """A work already on this server under another id (same metadata_id) is reused, and children follow it."""
    _seed("a")
    doc = portability.export_library()
    lib = doc["library"]
    lib["works"][0]["id"] = "remote-work"
    for t in ("editions", "media_assets", "work_contributors", "series_memberships", "work_tags"):
        for row in lib[t]:
            row["work_id"] = "remote-work"
    lib["editions"][0].update(id="remote-ed", metadata_id="md-remote-ed")
    lib["media_assets"][0].update(id="remote-asset", edition_id="remote-ed", format="pdf")
    lib["scan_candidates"][0]["match_work_id"] = "remote-work"
    lib["scan_candidates"][0]["match_edition_id"] = "remote-ed"
    lib["identifiers"] = []
    rep = portability.import_library(doc, "merge")
    assert rep["tables"]["works"] == {"create": 0, "update": 0, "skip": 1}
    assert db.one("SELECT work_id FROM editions WHERE id='remote-ed'")["work_id"] == "a-work"
    assert db.one("SELECT work_id FROM media_assets WHERE id='remote-asset'")["work_id"] == "a-work"


def test_import_rejects_invalid_schema():
    _seed("a")
    doc = portability.export_library()
    with TestClient(app) as c:
        for bad in ({**doc, "schema_version": 99}, {**doc, "schema_version": None}, [], {"schema_version": 1, "library": []}):
            r = c.post("/api/v1/admin/import", json=bad)
            assert r.status_code == 400, (bad if not isinstance(bad, dict) else bad.get("schema_version"), r.text)
        assert "schema_version" in c.post("/api/v1/admin/import", json={**doc, "schema_version": 2}).json()["detail"]["message"]
        assert c.post("/api/v1/admin/import", params={"mode": "upsert"}, json=doc).status_code == 422


def test_import_validation_reports_orphans_and_corrupt_rows(migrated_template, tmp_path):
    _seed("a")
    doc = portability.export_library()
    doc["library"]["editions"].append({**doc["library"]["editions"][0], "id": "orphan-ed", "metadata_id": None, "work_id": "no-such-work"})
    doc["library"]["media_files"].append({**doc["library"]["media_files"][0], "id": "orphan-file", "path": "/x", "asset_id": "no-such-asset"})
    with _fresh_database(migrated_template, tmp_path):
        with TestClient(app) as c:
            r = c.post("/api/v1/admin/import", json=doc)
            assert r.status_code == 400
            errors = r.json()["detail"]["errors"]
            assert {(e["table"], e["field"]) for e in errors} == {("editions", "work_id"), ("media_files", "asset_id")}
            assert db.all("SELECT id FROM works") == []  # nothing half-imported
            preview = c.post("/api/v1/admin/import", params={"mode": "dry_run"}, json=doc)
            assert preview.status_code == 200 and preview.json()["valid"] is False and len(preview.json()["errors"]) == 2

            corrupt = {**doc, "library": {**doc["library"], "works": [{"title": "no id"}], "bogus": []}}
            r = c.post("/api/v1/admin/import", json=corrupt)
            assert r.status_code == 400
            assert {e.get("table") for e in r.json()["detail"]["errors"]} == {"works", "bogus"}

            bad_column = {**doc, "library": {"works": [{"id": "w1", "title": None, "added_at": 1, "updated_at": 1}]}}
            r = c.post("/api/v1/admin/import", json=bad_column)
            assert r.status_code == 400 and r.json()["detail"]["errors"][0]["table"] == "works"
