"""Multi-book M4B packs (issue #776): grabbed when they cover a wanted book, cut at the book's chapter mark."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from app import db
from app.integrations import downloaders
from app.services import downloads, migration, packs, releases, scheduler

import helpers
from test_download_cancel import _client_row
from test_import_idempotent import add_root, prepare_import

PACK = "Magic Tree House Collection: Books 1-8 by Mary Pope Osborne [ENG / M4B] [VIP]"
MP3_PAIR = "A Good Night for Ghosts / Leprechaun in Late Winter by Mary Pope Osborne [ENG / MP3]"
CHAPTERS = [
    {"start": 0.0, "end": 5.75, "title": "Opening Credits"},
    {"start": 5.75, "end": 100.0, "title": "Book 1: Dinosaurs Before Dark"},
    {"start": 5.75, "end": 50.0, "title": "Book 1: Dinosaurs Before Dark: Chapter 1: Into the Woods"},
    {"start": 100.0, "end": 400.0, "title": "Book 2: The Knight at Dawn"},
    {"start": 400.0, "end": 900.0, "title": "Book 3: Mummies in the Morning"},
]


def _work(title="The Knight at Dawn", position="2"):
    wid = migration._find_or_create_stub({"title": title, "author": "Mary Pope Osborne", "identifiers": {}})
    sid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, "Magic Tree House", t, t))
        c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, position))
    return wid


def test_pack_range_and_coverage():
    series = [{"name": "Magic Tree House", "position": "2"}]
    assert packs.pack_range(PACK) == (1, 8)
    assert packs.pack_covers(PACK, series, "audiobook")
    assert not packs.pack_covers(PACK, [{"name": "Magic Tree House", "position": "9"}], "audiobook")
    assert not packs.pack_covers(PACK, series, "ebook")
    assert not packs.pack_covers(MP3_PAIR, series, "audiobook")   # no chapter marks: not supported
    assert not packs.pack_covers("Magic Tree House: Graphic Novels (Books 1-6) [M4B]", series, "audiobook")
    assert not packs.pack_covers(PACK, [{"name": "Other Saga", "position": "2"}], "audiobook")


def test_plan_cut_uses_book_marks_not_chapter_marks():
    cut = packs.plan_cut(CHAPTERS, 900.0, "2", "The Knight at Dawn")
    assert (cut["start"], cut["end"]) == (100.0, 400.0)
    last = packs.plan_cut(CHAPTERS, 900.0, "3", "Something Else")   # matched by position
    assert (last["start"], last["end"]) == (400.0, 900.0)
    assert packs.plan_cut(CHAPTERS, 900.0, "7", "No Such Book") is None
    assert packs.plan_cut([{"start": 0, "end": 9, "title": "Part 1"}], 9.0, "1", "X") is None


def test_scorer_accepts_the_pack_for_a_wanted_book_and_still_rejects_the_pair():
    wid = _work()
    score, comps, rejected, parsed = releases.score_release(wid, "audiobook", {"guid": "g", "title": PACK, "download_url": "x", "size": 1}, None)
    assert parsed["pack"] and not rejected
    assert any(c["label"] == "Multi-book pack covers this book" for c in comps)
    _, _, rejected, parsed = releases.score_release(wid, "audiobook", {"guid": "g2", "title": MP3_PAIR, "download_url": "x", "size": 1}, None)
    assert rejected and not parsed["pack"]


def _search(monkeypatch, wid, items):
    monkeypatch.setattr(scheduler.releases, "search_releases", lambda w, k, automatic=False: {"items": items})


def _rel(wid, title, guid):
    rid = db.uid()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO releases(id,work_id,asset_kind,indexer_guid,protocol,raw_title,download_url,rejected,score,created_at) VALUES (?,?,?,?,?,?,?,0,90,?)",
            (rid, wid, "audiobook", guid, "torrent", title, "http://idx.test/1", db.now()),
        )
    return rid


def test_wanted_search_grabs_the_pack_only_when_no_single_book_release_exists(monkeypatch):
    wid = _work()
    helpers.want(wid, "audiobook")
    _client_row("transmission")
    adds = []
    monkeypatch.setattr(downloaders, "add", lambda c, rel: adds.append(rel["raw_title"]) or {"ok": True, "id": f"h{len(adds)}"})
    pack_id, single_id = _rel(wid, PACK, "gp"), _rel(wid, "The Knight at Dawn by Mary Pope Osborne [ENG / M4B]", "gs")
    pack = {"id": pack_id, "rejected": False, "score": 150, "title": PACK, "parsed": {"pack": True}}
    single = {"id": single_id, "rejected": False, "score": 120, "title": "The Knight at Dawn by Mary Pope Osborne [ENG / M4B]", "parsed": {}}
    _search(monkeypatch, wid, [pack, single])
    assert scheduler._wanted_search()["grabbed"] == 1
    assert adds == ["The Knight at Dawn by Mary Pope Osborne [ENG / M4B]"]   # the single-book release wins


def test_wanted_search_grabs_the_pack_when_it_is_all_there_is(monkeypatch):
    wid = _work()
    helpers.want(wid, "audiobook")
    _client_row("transmission")
    adds = []
    monkeypatch.setattr(downloaders, "add", lambda c, rel: adds.append(rel["raw_title"]) or {"ok": True, "id": "h1"})
    pack = {"id": _rel(wid, PACK, "gp"), "rejected": False, "score": 150, "title": PACK, "parsed": {"pack": True}}
    _search(monkeypatch, wid, [pack])
    assert scheduler._wanted_search()["grabbed"] == 1
    assert adds == [PACK]


def _pack_download(tmp_path, monkeypatch):
    wid = _work()
    aid = helpers.want(wid, "audiobook")
    cid = _client_row("transmission")
    rid, did, t = _rel(wid, PACK, "gp"), db.uid(), db.now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO downloads(id,work_id,asset_id,release_id,client_id,client_download_id,state,protocol,source_title,progress,added_at,updated_at)"
            " VALUES (?,?,?,?,?,?,'completed','torrent',?,1,?,?)", (did, wid, aid, rid, cid, "hash", PACK, t, t))
    add_root(tmp_path / "audio", "managed", "audiobook")
    src = prepare_import(tmp_path, did, ["Magic Tree House Collection Books 1-8.m4b"], {"Magic Tree House Collection Books 1-8.m4b": b"PACKAUDIO" * 100})
    monkeypatch.setattr(packs, "probe_chapters", lambda p: (CHAPTERS, 900.0))
    return did, wid, aid, src


def test_import_cuts_the_wanted_book_into_the_library_and_leaves_the_download_untouched(tmp_path, monkeypatch):
    did, wid, aid, src = _pack_download(tmp_path, monkeypatch)
    cuts = []

    def fake_cut(s, dest, cut, title):
        cuts.append((s, cut["start"], cut["end"], title))
        dest.write_bytes(b"BOOK2" * 40)

    monkeypatch.setattr(packs, "cut_book", fake_cut)
    before = (src / "Magic Tree House Collection Books 1-8.m4b").read_bytes()
    result = downloads.import_completed(did)
    assert len(result["files"]) == 1
    assert cuts == [(src / "Magic Tree House Collection Books 1-8.m4b", 100.0, 400.0, "The Knight at Dawn")]
    row = db.one("SELECT path,size_bytes FROM media_files WHERE asset_id=?", (aid,))
    assert row["path"].startswith(str(tmp_path / "audio")) and row["size_bytes"] == 200
    assert (src / "Magic Tree House Collection Books 1-8.m4b").read_bytes() == before
    assert db.one("SELECT status FROM media_assets WHERE id=?", (aid,))["status"] == "owned"


def test_import_of_a_pack_without_a_mark_for_the_book_fails_and_is_blocklisted(tmp_path, monkeypatch):
    did, wid, aid, _ = _pack_download(tmp_path, monkeypatch)
    monkeypatch.setattr(packs, "probe_chapters", lambda p: ([{"start": 0.0, "end": 9.0, "title": "Chapter 1"}], 9.0))
    with pytest.raises(ValueError, match="cannot be split"):
        downloads.import_completed(did)
    assert db.one("SELECT state FROM downloads WHERE id=?", (did,))["state"] == "import_failed"
    assert db.one("SELECT COUNT(*) n FROM media_files")["n"] == 0
    assert db.one("SELECT COUNT(*) n FROM blocklist")["n"] == 1


def test_cut_book_runs_ffmpeg_with_stream_copy_between_the_marks(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        open(cmd[-1], "wb").write(b"x")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(packs.convert_audio, "tool", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(packs.subprocess, "run", fake_run)
    dest = tmp_path / "book.m4b"
    packs.cut_book(tmp_path / "pack.m4b", dest, {"start": 100.0, "end": 400.0}, "The Knight at Dawn")
    cmd = seen["cmd"]
    assert dest.read_bytes() == b"x"
    assert cmd[cmd.index("-ss") + 1] == "100.000" and cmd[cmd.index("-to") + 1] == "400.000"
    assert cmd[cmd.index("-c") + 1] == "copy" and "-y" in cmd


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")
def test_real_ffmpeg_splits_a_chaptered_m4b(tmp_path):
    meta = tmp_path / "m.txt"
    meta.write_text(";FFMETADATA1\n" + "".join(
        f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={s}\nEND={e}\ntitle={t}\n" for s, e, t in
        [(0, 2000, "Opening Credits"), (2000, 4000, "Book 1: Dinosaurs Before Dark"), (4000, 7000, "Book 2: The Knight at Dawn")]))
    src = tmp_path / "pack.m4b"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=7", "-i", str(meta), "-map_metadata", "1", "-c:a", "aac", "-f", "ipod", str(src)], check=True)
    out = tmp_path / "book2.m4b"
    cut = packs.split_for_work(src, out, "2", "The Knight at Dawn")
    assert cut["start"] == 4.0
    _, duration = packs.probe_chapters(out)
    assert 2.5 < duration < 3.5
