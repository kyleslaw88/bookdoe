"""A release of the wrong media kind is never grabbed, and a good release is not blocklisted for it."""
from __future__ import annotations

import pytest

from app import db
from app.integrations import downloaders
from app.services import downloads, migration, releases

import helpers
from test_download_cancel import _client_row
from test_import_idempotent import add_root, prepare_import

EPUB = "High Tide in Hawaii by Mary Pope Osborne [ENG / EPUB]"
M4B = "Dinosaurs Before Dark [B00FO1I7NW] [ENG / M4B]"


@pytest.mark.parametrize("kind,title,bad", [("audiobook", EPUB, "epub"), ("ebook", M4B, "m4b")])
def test_scorer_rejects_the_other_kinds_format(kind, title, bad):
    work_id = migration._find_or_create_stub({"title": "High Tide in Hawaii", "author": "Mary Pope Osborne", "identifiers": {}})
    _, _, rejected, _ = releases.score_release(work_id, kind, {"guid": "g", "title": title, "download_url": "x", "size": 1}, None)
    assert any(bad in r for r in rejected)


def test_scorer_accepts_the_right_kind_and_bundles():
    work_id = migration._find_or_create_stub({"title": "High Tide in Hawaii", "author": "Mary Pope Osborne", "identifiers": {}})
    for kind, title in (("audiobook", "High Tide in Hawaii [ENG / M4B]"), ("ebook", EPUB), ("audiobook", "High Tide in Hawaii EPUB + M4B")):
        _, _, rejected, _ = releases.score_release(work_id, kind, {"guid": "g", "title": title, "download_url": "x", "size": 1}, None)
        assert not any("Format" in r for r in rejected)


@pytest.mark.parametrize("kind,title", [("audiobook", EPUB), ("ebook", M4B)])
def test_grab_and_force_grab_refuse_the_other_kinds_release(kind, title, monkeypatch):
    work_id = migration._find_or_create_stub({"title": "Dinosaurs Before Dark", "author": "Mary Pope Osborne", "identifiers": {}})
    helpers.want(work_id, kind)
    _client_row("sabnzbd")
    adds = []
    monkeypatch.setattr(downloaders, "add", lambda c, rel: adds.append(rel) or {"ok": True, "id": "j"})
    rid = db.uid()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO releases(id,work_id,asset_kind,indexer_guid,protocol,raw_title,download_url,rejected,score,created_at) VALUES (?,?,?,?,?,?,?,0,90,?)",
            (rid, work_id, kind, "g1", "usenet", title, "http://idx.test/1", db.now()),
        )
    for grab in (downloads.grab_release, downloads.force_grab_release):
        with pytest.raises(ValueError, match="not a"):
            grab(rid)
    assert not adds
    assert db.one("SELECT COUNT(*) n FROM downloads")["n"] == 0


def test_no_files_for_one_kind_does_not_blocklist_a_release_that_imported_for_the_other(tmp_path):
    """The epub imported for the ebook; the audiobook slot shares the client job and finds no audio."""
    work_id = migration._find_or_create_stub({"title": "High Tide in Hawaii", "author": "Mary Pope Osborne", "identifiers": {}})
    ebook_asset = helpers.want(work_id, "ebook")
    audio_asset = helpers.want(work_id, "audiobook")
    cid = _client_row("transmission")
    rid, t = db.uid(), db.now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO releases(id,work_id,asset_kind,indexer_guid,protocol,raw_title,download_url,rejected,score,created_at) VALUES (?,?,?,?,?,?,?,0,90,?)",
            (rid, work_id, "ebook", "g-epub", "torrent", EPUB, "http://idx.test/1", t),
        )
    ids = {}
    for kind, asset in (("ebook", ebook_asset), ("audiobook", audio_asset)):
        ids[kind] = db.uid()
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO downloads(id,work_id,asset_id,release_id,client_id,client_download_id,state,protocol,source_title,progress,added_at,updated_at)"
                " VALUES (?,?,?,?,?,?,'completed','torrent',?,1,?,?)",
                (ids[kind], work_id, asset, rid, cid, "hash-1", EPUB, t, t),
            )
    add_root(tmp_path / "ebooks", "managed", "ebook")
    add_root(tmp_path / "audio", "managed", "audiobook")
    prepare_import(tmp_path, ids["ebook"], ["book.epub"])
    downloads.import_completed(ids["ebook"])
    with db.tx() as conn:  # the audiobook slot points at the same payload
        conn.execute("UPDATE downloads SET state='completed',download_path=(SELECT download_path FROM downloads WHERE id=?) WHERE id=?", (ids["ebook"], ids["audiobook"]))
    with pytest.raises(ValueError, match="No supported media files"):
        downloads.import_completed(ids["audiobook"])
    assert db.one("SELECT COUNT(*) n FROM blocklist")["n"] == 0
    assert db.one("SELECT state FROM downloads WHERE id=?", (ids["audiobook"],))["state"] == "import_failed"
    assert db.one("SELECT status FROM media_assets WHERE id=?", (ebook_asset,))["status"] == "owned"
    assert db.one("SELECT status FROM media_assets WHERE id=?", (audio_asset,))["status"] == "missing"
