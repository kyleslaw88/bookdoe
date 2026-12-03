"""Removing or replacing ONE file of an ebook asset: moved to the root's trash, record/progress/metadata kept, never the last file."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import filetrash, paths

import conv_fixtures as cf
from test_redundant_files_trash import _book, _trash_rows


def _two(tmp_path, mode="managed"):
    """One ebook asset with two different grabs (a text epub and an old image-only epub)."""
    rt = cf.root(tmp_path, mode)
    w, aid, (old, new) = _book(rt, "Dinosaurs Before Dark", files=[("Dino/Dinosaurs Before Dark - 2006.epub", b"image-only" * 50, {}),
                                                                   ("Dino/Dinosaurs Before Dark - 2006 (2).epub", b"text epub" * 70, {})])
    return rt, w, aid, old, new


def test_removing_one_file_moves_it_to_trash_and_keeps_the_asset_and_the_other_file(tmp_path):
    rt, w, aid, old, new = _two(tmp_path)
    path = Path(db.one("SELECT path FROM media_files WHERE id=?", (old,))["path"])
    before = db.one("SELECT * FROM media_assets WHERE id=?", (aid,))
    out = filetrash.remove_asset_file(w, aid, old, {"id": "admin-1"})
    assert out["bytes_moved"] == 500 and not path.exists()
    (row,) = _trash_rows("trashed")
    assert Path(row["trash_path"]).is_file() and paths.TRASH_DIR_NAME in row["trash_path"] and row["keeper_file_id"] == new
    assert [r["id"] for r in db.all("SELECT id FROM media_files WHERE asset_id=?", (aid,))] == [new]
    assert dict(db.one("SELECT * FROM media_assets WHERE id=?", (aid,))) == dict(before)
    assert db.one("SELECT 1 x FROM works WHERE id=?", (w,))
    assert db.one("SELECT 1 x FROM history WHERE work_id=? AND message LIKE 'Removed Dinosaurs Before Dark - 2006.epub%'", (w,))


def test_removal_keeps_progress_and_metadata_and_can_be_restored(tmp_path):
    rt, w, aid, old, new = _two(tmp_path)
    cols = {c["name"] for c in db.all("PRAGMA table_info(users)")}
    row = {"id": db.uid(), "username": "reader", "password_hash": "x", "created_at": db.now(), "updated_at": db.now()}
    row = {k: v for k, v in row.items() if k in cols}
    with db.tx() as conn:
        conn.execute(f"INSERT INTO users({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))  # nosec B608
        conn.execute("INSERT INTO media_progress(asset_id,user_id,work_id,kind,file_id,position,location,percent,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (aid, row["id"], w, "ebook", old, 0, "epubcfi(/6/4)", 0.4, db.now()))
    meta = dict(db.one("SELECT * FROM works WHERE id=?", (w,)))
    filetrash.remove_asset_file(w, aid, old)
    p = db.one("SELECT * FROM media_progress WHERE asset_id=?", (aid,))
    assert p and p["percent"] == 0.4 and p["location"] == "epubcfi(/6/4)"
    assert dict(db.one("SELECT * FROM works WHERE id=?", (w,))) == meta
    (t,) = _trash_rows("trashed")
    assert filetrash.restore(t["id"])["status"] == "restored"
    assert len(db.all("SELECT id FROM media_files WHERE asset_id=?", (aid,))) == 2


def test_the_last_file_of_an_asset_cannot_be_removed(tmp_path):
    rt, w, aid, old, new = _two(tmp_path)
    filetrash.remove_asset_file(w, aid, old)
    path = Path(db.one("SELECT path FROM media_files WHERE id=?", (new,))["path"])
    with pytest.raises(filetrash.TrashError) as exc:
        filetrash.remove_asset_file(w, aid, new)
    assert exc.value.code == "last_copy" and path.is_file()
    assert [r["id"] for r in db.all("SELECT id FROM media_files WHERE asset_id=?", (aid,))] == [new]


def test_a_file_of_another_asset_or_work_is_refused(tmp_path):
    rt, w, aid, old, new = _two(tmp_path)
    w2, aid2, (other,) = _book(rt, "Other", files=[("o/other.epub", b"o" * 30, {})])
    for args in ((w, aid2, old), (w2, aid, old), (w, aid, "nope")):
        with pytest.raises(filetrash.TrashError) as exc:
            filetrash.remove_asset_file(*args)
        assert exc.value.code == "not_found"
    assert db.one("SELECT COUNT(*) n FROM media_files")["n"] == 3


def test_replace_with_names_the_file_that_stays_and_must_be_in_the_same_asset(tmp_path):
    rt, w, aid, old, new = _two(tmp_path)
    w2, aid2, (other,) = _book(rt, "Other", files=[("o/other.epub", b"o" * 30, {})])
    with pytest.raises(filetrash.TrashError) as exc:
        filetrash.remove_asset_file(w, aid, old, replace_with=other)
    assert exc.value.code == "not_found"
    with pytest.raises(filetrash.TrashError):
        filetrash.remove_asset_file(w, aid, old, replace_with=old)
    filetrash.remove_asset_file(w, aid, old, replace_with=new)
    assert _trash_rows("trashed")[0]["keeper_file_id"] == new


def test_a_file_in_an_adopted_root_loses_only_its_record(tmp_path):
    rt, w, aid, old, new = _two(tmp_path, "adopt")
    path = Path(db.one("SELECT path FROM media_files WHERE id=?", (old,))["path"])
    out = filetrash.remove_asset_file(w, aid, old)
    assert out["bytes_record_only"] == 500 and path.is_file()
    assert [r["id"] for r in db.all("SELECT id FROM media_files WHERE asset_id=?", (aid,))] == [new]


def test_api_needs_confirm_and_reports_last_file_as_409(tmp_path):
    rt, w, aid, old, new = _two(tmp_path)
    client = TestClient(app)
    url = f"/api/v1/works/{w}/assets/{aid}/files/{old}/remove"
    assert client.post(url, json={}).status_code == 400
    assert db.one("SELECT 1 x FROM media_files WHERE id=?", (old,))
    r = client.post(url, json={"confirm": True, "replace_with": new})
    assert r.status_code == 200 and r.json()["removed"][0]["file_id"] == old
    r = client.post(f"/api/v1/works/{w}/assets/{aid}/files/{new}/remove", json={"confirm": True})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "last_copy"
    assert client.post(f"/api/v1/works/{w}/assets/{aid}/files/nope/remove", json={"confirm": True}).status_code == 404


def test_asset_files_panel_reads_the_work_from_a_route_that_exists():
    """The panel's work fetch 404'd (/api/v1/works/<id> is not a route), which failed ui-player-e2e's no-HTTP-error check on every book page."""
    import re
    src = (Path(__file__).resolve().parent.parent / "app" / "static" / "merge.js").read_text()
    body = src[src.index("export async function assetFilesPanel"):]
    body = body[:body.index("\n}\n")]
    paths_used = {re.sub(r"\$\{[^}]*\}", "{x}", m) for m in re.findall(r"api\(`(/api/v1/[^`?]*)`", body) if "remove" not in m}
    assert paths_used == {"/api/v1/library/{x}"}
    assert any(r.path == "/api/v1/library/{work_id}" and "GET" in r.methods for r in app.routes)
