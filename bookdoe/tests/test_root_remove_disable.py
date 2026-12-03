"""Roots can be renamed, disabled and removed through the API (#847)."""
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import managedbuild
from tests.helpers import own


def _add(c, tmp_path, name="One-off"):
    d = tmp_path / name
    d.mkdir()
    (d / "keep.txt").write_text("x")
    r = c.post("/api/v1/roots", json={"name": name, "path": str(d), "media_kind": "audiobook"})
    assert r.status_code == 200, r.text
    return r.json()["id"], d


def _work(title="Dinosaurs Before Dark"):
    wid, t = db.uid(), db.now()
    with db.tx() as conn:
        conn.execute("INSERT INTO works(id,title,sort_title,added_at,updated_at) VALUES (?,?,?,?,?)", (wid, title, title, t, t))
    return wid


def _file(asset_id, path, missing=0):
    with db.tx() as conn:
        conn.execute("INSERT INTO media_files(id,asset_id,path,size_bytes,missing,discovered_at) VALUES (?,?,?,?,?,?)",
                     (db.uid(), asset_id, str(path), 1, missing, db.now()))


def test_methods_are_no_longer_405(tmp_path):
    with TestClient(app) as c:
        assert c.patch("/api/v1/roots/nope", json={"enabled": False}).status_code == 404
        assert c.delete("/api/v1/roots/nope").status_code == 404


def test_disable_enable_rename_with_history(tmp_path):
    with TestClient(app) as c:
        rid, _ = _add(c, tmp_path)
        r = c.patch(f"/api/v1/roots/{rid}", json={"enabled": False})
        assert r.status_code == 200 and r.json()["enabled"] == 0
        assert db.one("SELECT 1 FROM history WHERE event_type='root.disabled'") is not None
        r = c.patch(f"/api/v1/roots/{rid}", json={"enabled": True, "name": "Renamed"})
        assert r.json()["enabled"] == 1 and r.json()["name"] == "Renamed"
        assert c.patch(f"/api/v1/roots/{rid}", json={"name": ""}).status_code == 422


def test_disabled_root_is_skipped_by_scan(tmp_path):
    with TestClient(app) as c:
        rid, _ = _add(c, tmp_path)
        c.patch(f"/api/v1/roots/{rid}", json={"enabled": False})
        r = c.post(f"/api/v1/roots/{rid}/scan", json={})
        assert r.status_code == 400 and "disabled" in r.text
        assert db.one("SELECT COUNT(*) n FROM scan_runs WHERE root_folder_id=?", (rid,))["n"] == 0
        c.patch(f"/api/v1/roots/{rid}", json={"enabled": True})
        assert c.post(f"/api/v1/roots/{rid}/scan", json={}).status_code == 200


def test_delete_empty_root_drops_candidates_keeps_files(tmp_path):
    with TestClient(app) as c:
        rid, d = _add(c, tmp_path)
        run = db.uid()
        with db.tx() as conn:
            conn.execute("INSERT INTO scan_runs(id,root_folder_id,status,started_at) VALUES (?,?,'done',?)", (run, rid, db.now()))
            conn.execute("INSERT INTO scan_candidates(id,scan_run_id,path,media_kind,detected_json,status,created_at) VALUES (?,?,?,?,?,?,?)",
                         (db.uid(), run, str(d / "a.m4b"), "audiobook", "{}", "unmatched", db.now()))
        assert c.delete(f"/api/v1/roots/{rid}").status_code == 200
        assert rid not in [r["id"] for r in c.get("/api/v1/roots").json()["items"]]
        assert (d / "keep.txt").exists()
        assert db.one("SELECT COUNT(*) n FROM scan_candidates")["n"] == 0
        assert db.one("SELECT 1 FROM history WHERE event_type='root.deleted'") is not None


def test_delete_refused_when_owned_asset_has_only_file_there(tmp_path):
    with TestClient(app) as c:
        rid, d = _add(c, tmp_path)
        wid = _work()
        aid = own(wid, "audiobook", "m4b")
        _file(aid, d / "book.m4b")
        r = c.delete(f"/api/v1/roots/{rid}")
        assert r.status_code == 409
        body = r.json()
        assert body["works"][0]["work_id"] == wid and "Dinosaurs Before Dark" in body["detail"]
        assert db.one("SELECT 1 FROM root_folders WHERE id=?", (rid,)) is not None
        # a second, present copy elsewhere makes the root removable; the file record stays
        _file(aid, tmp_path / "elsewhere" / "book.m4b")
        assert c.delete(f"/api/v1/roots/{rid}").status_code == 200
        assert db.one("SELECT COUNT(*) n FROM media_files WHERE asset_id=?", (aid,))["n"] == 2


def test_copy_that_is_missing_does_not_count(tmp_path):
    with TestClient(app) as c:
        rid, d = _add(c, tmp_path)
        aid = own(_work(), "audiobook", "m4b")
        _file(aid, d / "book.m4b")
        _file(aid, tmp_path / "gone.m4b", missing=1)
        assert c.delete(f"/api/v1/roots/{rid}").status_code == 409


def test_preserved_source_is_marked_and_undo_says_why(tmp_path):
    with TestClient(app) as c:
        rid, d = _add(c, tmp_path)
        cid = db.uid()
        with db.tx() as conn:
            conn.execute("INSERT INTO managed_copies(id,kind,source_path,source_root_id,source_row_json,managed_path,created_at) "
                         "VALUES (?,'copy',?,?,'{\"adopted\":1}',?,?)", (cid, str(d / "o.m4b"), rid, str(tmp_path / "m.m4b"), db.now()))
        r = c.delete(f"/api/v1/roots/{rid}")
        assert r.status_code == 200 and r.json()["preserved_sources_marked"] == 1
        row = db.one("SELECT * FROM managed_copies WHERE id=?", (cid,))
        assert db.json_load(row["source_row_json"])["source_root_removed"] is True
        assert db.json_load(row["source_row_json"])["adopted"] == 1
        with pytest.raises(managedbuild.BuildRefused) as ei:
            managedbuild._undo_group([row], None)
        assert ei.value.code == "source_root_removed"
