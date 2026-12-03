"""Issue #849: adopted multi-file audiobooks take their part numbers from the track tag; managed as_is builds follow it."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from app import db
from app.migration_steps import audiobook_part_numbers as step
from app.services import managedbuild as mb, migration, scanner

import mb_fixtures as F

TITLE = "Magic Tree House - 10 - Ghost Town at Sundown"
# (file name, track tag) exactly as ffprobe read book 10: names are not in chapter order, the tags are.
BOOK10 = [
    ("Magic Tree House 10 - Ghost Town at Sundown 5.mp3", "1/9"), ("Magic Tree House 10 - Ghost Town at Sundown 6.mp3", "2/9"),
    ("Magic Tree House 10 - Ghost Town at Sundown 7.mp3", "3/9"), ("Magic Tree House 10 - Ghost Town at Sundown 8.mp3", "4/9"),
    ("Magic Tree House 10 - Ghost Town at Sundown 9.mp3", "5/9"), ("Magic Tree House 10 - Ghost Town at Sundown 10.mp3", "6/9"),
    ("Magic Tree House 10 - Ghost Town at Sundown.mp3", "7/9"), ("Magic Tree House 10 - Ghost Town at Sundown 1.mp3", "8/9"),
    ("Magic Tree House 10 - Ghost Town at Sundown 4.mp3", "9/9"),
]


@pytest.fixture
def lib(tmp_path):
    return F.library(tmp_path)


def _adopt(lib, files):
    """Adopt each (name, track tag or None) as a scan candidate of one new audiobook work; returns (work id, asset id)."""
    folder = lib["audiobooks"]["path"] / TITLE
    folder.mkdir(parents=True, exist_ok=True)
    w = migration._find_or_create_stub({"title": TITLE, "author": "Mary Pope Osborne", "identifiers": {}})
    run = db.uid()
    with db.tx() as c:
        c.execute("INSERT INTO scan_runs(id,root_folder_id,status,started_at) VALUES (?,?,'completed',?)", (run, lib["audiobooks"]["id"], db.now()))
    asset = None
    for name, track in files:
        p = folder / name
        p.write_bytes(os.urandom(300))
        tags = {"title": name} | ({"track": track} if track else {})
        cid = db.uid()
        with db.tx() as c:
            c.execute("INSERT INTO scan_candidates(id,scan_run_id,path,media_kind,detected_json,match_work_id,status,created_at) "
                      "VALUES (?,?,?,'audiobook',?,?,'matched',?)",
                      (cid, run, str(p), db.json_dump({"size_bytes": 300, "embedded_tags": tags}), w, db.now()))
        asset = scanner.adopt_candidate(cid)
    return w, asset


def _parts(asset):
    return {Path(r["path"]).name: r["part_number"] for r in db.all("SELECT path,part_number FROM media_files WHERE asset_id=?", (asset,))}


def test_adopt_sets_part_numbers_from_the_track_tags(lib):
    _, asset = _adopt(lib, BOOK10)
    assert _parts(asset) == {n: int(t.split("/")[0]) for n, t in BOOK10}


def test_managed_as_is_plan_names_and_orders_the_copies_by_track(lib):
    _adopt(lib, BOOK10)
    plan = mb.create_plan({"mode": "as_is"})
    items = mb.list_items(plan["plan_id"])["items"]
    items = sorted(items, key=lambda i: i["part_index"])
    assert [Path(i["source_path"]).name for i in items] == [n for n, _ in BOOK10]
    assert [Path(i["dest_path"]).name for i in items] == [f"{TITLE} - {n:02d}.mp3" for n in range(1, 10)]


def test_missing_tags_keep_filename_order_and_no_part_numbers(lib):
    files = [(n, t if i else None) for i, (n, t) in enumerate(BOOK10)]      # first file has no track tag
    _, asset = _adopt(lib, files)
    assert set(_parts(asset).values()) == {None}


def test_duplicate_track_numbers_are_left_alone(lib):
    files = [(n, "1/9" if i == 1 else t) for i, (n, t) in enumerate(BOOK10)]
    _, asset = _adopt(lib, files)
    assert set(_parts(asset).values()) == {None}


def test_a_single_file_keeps_no_part_number(lib):
    _, asset = _adopt(lib, BOOK10[:1])
    assert set(_parts(asset).values()) == {None}


def test_backfill_numbers_old_assets_once_and_leaves_set_ones(lib):
    _, asset = _adopt(lib, BOOK10)
    with db.tx() as c:
        c.execute("UPDATE media_files SET part_number=NULL WHERE asset_id=?", (asset,))
    with db.tx() as c:
        out = step._migrate_audiobook_part_numbers(c)
        assert out["files_numbered"] == 9
        again = step._migrate_audiobook_part_numbers(c)
        assert again["files_numbered"] == 0
    assert _parts(asset) == {n: int(t.split("/")[0]) for n, t in BOOK10}
    # an asset with a part number already set is not touched
    with db.tx() as c:
        c.execute("UPDATE media_files SET part_number=NULL WHERE asset_id=?", (asset,))
        c.execute("UPDATE media_files SET part_number=7 WHERE path LIKE '%Sundown 5.mp3'")
        assert step._migrate_audiobook_part_numbers(c)["files_numbered"] == 0
    assert _parts(asset)["Magic Tree House 10 - Ghost Town at Sundown 5.mp3"] == 7


def test_player_manifest_and_present_files_follow_the_track_tag_without_part_numbers(lib):
    from app.services import conversion, reader
    w, asset = _adopt(lib, BOOK10)
    with db.tx() as c:
        c.execute("UPDATE media_files SET part_number=NULL WHERE asset_id=?", (asset,))
    user = db.one("SELECT * FROM users LIMIT 1") or {"id": "u", "role": "admin"}
    want = [n for n, _ in BOOK10]
    assert [Path(f["path"]).name for f in conversion._present_files(asset)] == want
    m = reader.manifest(w, asset, user)
    ids = {r["id"]: Path(r["path"]).name for r in db.all("SELECT id,path FROM media_files WHERE asset_id=?", (asset,))}
    assert [ids[f["id"]] for f in m["files"]] == want
