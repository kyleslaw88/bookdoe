"""#213: what the Audiobookshelf bridge (bridge/audiobookshelf) streams from: bookdoe's file route seeks in
large m4b and mp3 files with the right content type, answers the first byte of a mid-file Range quickly,
and the audio manifest carries chapters from the file's tags or, failing that, the ones stored at scan time.
The bridge side (its ABS routes, auth and path checks) is tested in bridge/audiobookshelf/tests."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import db
from app import main as main_module
from app.services import migration, reader

from test_reader import _asset, _file, _root

app = main_module.app
GIB = 2 ** 30


def _large_book(tmp_path, ext, size):
    """A sparse file of `size` bytes (cheap on disk) with a marker written in the middle."""
    _root(tmp_path, "audiobook")
    work_id = migration._find_or_create_stub({"title": f"Large {ext}", "author": "Author", "identifiers": {}})
    aid = _asset(work_id, "audiobook", ext)
    p = tmp_path / f"large.{ext}"
    mid = size // 2 + 12345
    marker = bytes(range(256)) * 256  # 64 KiB
    with open(p, "wb") as fh:
        fh.write(b"\x00\x00\x00\x20ftypM4B " if ext == "m4b" else b"ID3\x04\x00\x00\x00\x00\x00\x00")
        fh.truncate(size)
        fh.seek(mid)
        fh.write(marker)
    return work_id, _file(aid, p, duration=36000), mid, marker, size


@pytest.mark.parametrize("ext,ctype", [("m4b", "audio/mp4"), ("mp3", "audio/mpeg")])
def test_a_range_in_the_middle_of_a_large_file_streams_with_its_type_and_the_first_byte_is_quick(tmp_path, ext, ctype):
    work_id, fid, mid, marker, size = _large_book(tmp_path, ext, 3 * GIB)  # past 2 GiB: 64-bit offsets
    url = f"/api/v1/library/{work_id}/files/{fid}"
    with TestClient(app) as c:
        c.get(url, headers={"Range": "bytes=0-1"})  # warm the app (first request opens the db, the routes)
        started = time.perf_counter()
        with c.stream("GET", url, headers={"Range": f"bytes={mid}-{mid + len(marker) - 1}"}) as r:
            chunks = r.iter_bytes()
            first = next(chunks)
            first_byte = time.perf_counter() - started
            body = first + b"".join(chunks)
    assert r.status_code == 206
    assert r.headers["content-type"].startswith(ctype)
    assert r.headers["content-range"] == f"bytes {mid}-{mid + len(marker) - 1}/{size}"
    assert r.headers["accept-ranges"] == "bytes"
    assert body == marker
    assert first_byte < 0.5, f"first byte after {first_byte * 1000:.0f} ms"


def test_an_open_ended_range_seeks_to_the_tail_of_a_large_file(tmp_path):
    work_id, fid, _, _, size = _large_book(tmp_path, "m4b", 3 * GIB)
    with TestClient(app) as c:
        r = c.get(f"/api/v1/library/{work_id}/files/{fid}", headers={"Range": f"bytes={size - 10}-"})
    assert r.status_code == 206 and len(r.content) == 10
    assert r.headers["content-range"] == f"bytes {size - 10}-{size - 1}/{size}"


def _one_file_book(tmp_path, embedded):
    _root(tmp_path, "audiobook")
    work_id = migration._find_or_create_stub({"title": "Tagged Book", "author": "Author", "identifiers": {}})
    aid = _asset(work_id, "audiobook", "m4b")
    p = tmp_path / "book.m4b"
    p.write_bytes(b"\x00\x00\x00\x20ftypM4B " + bytes(100))
    fid = _file(aid, p, duration=600)
    with db.tx() as conn:
        conn.execute("UPDATE media_files SET embedded_json=? WHERE id=?", (json.dumps(embedded), fid))
    return work_id, aid


def test_the_manifest_falls_back_to_the_chapters_stored_at_scan_time(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "_ffprobe_chapters", lambda path: [])  # no ffprobe on this host now
    reader._CHAPTER_CACHE.clear()
    work_id, aid = _one_file_book(tmp_path, {"chapters": [
        {"start": 0.0, "end": 300.0, "title": "Opening"}, {"start": 300.0, "end": 600.0, "title": None},
        {"start": None, "end": 1.0, "title": "broken"}]})
    with TestClient(app) as c:
        m = c.get(f"/api/player/v1/audio/{work_id}/{aid}").json()
    assert m["chapters"] == [{"index": 0, "title": "Opening", "start": 0.0, "end": 300.0},
                             {"index": 1, "title": "Chapter 2", "start": 300.0, "end": 600.0}]


def test_chapters_read_from_the_file_tags_win_over_the_stored_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "_ffprobe_chapters", lambda path: [{"index": 0, "title": "From tags", "start": 0.0, "end": 600.0}])
    reader._CHAPTER_CACHE.clear()
    work_id, aid = _one_file_book(tmp_path, {"chapters": [{"start": 0.0, "end": 600.0, "title": "Stored"}]})
    with TestClient(app) as c:
        m = c.get(f"/api/player/v1/audio/{work_id}/{aid}").json()
    assert [ch["title"] for ch in m["chapters"]] == ["From tags"]
