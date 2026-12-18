"""Whisper sync: ebook and audiobook positions of one work are matched within a tolerance."""
import pytest

from app import db
from app.services import reader, whispersync

from test_player_personal_state import _book, family, local_mode  # noqa: F401

BASE = "/api/player/v1"


def _two_part_audio(tmp_path, work_id):
    """Give the work's audiobook a second 3600 s track (the helper's first is 3600 s)."""
    import helpers
    aid = helpers.own(work_id, "audiobook", "mp3")
    ids = []
    for n in (1, 2):
        p = tmp_path / f"part{n}.mp3"
        p.write_bytes(b"ID3" * 30)
        fid = db.uid()
        with db.tx() as conn:
            conn.execute("INSERT INTO media_files(id,asset_id,path,size_bytes,duration_seconds,embedded_json,part_number,adopted,managed,missing,discovered_at) VALUES (?,?,?,?,?,'{}',?,1,0,0,?)",
                         (fid, aid, str(p), 90, 3600, n, db.now()))
        ids.append(fid)
    return aid, ids


@pytest.fixture
def both(family, tmp_path):  # noqa: F811
    w, ebook, _ = family["adult"]
    audio, ids = _two_part_audio(tmp_path, w)
    c, h = family["jane"]
    uid = c.get("/api/v1/auth/me").json()["user"]["id"]
    return c, h, w, ebook, audio, ids, uid


def test_auto_audio_save_updates_ebook(both):
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, audio, uid, file_id=ids[1], position=1800.0, location=None, percent=None)
    got = reader.get_progress(ebook, uid)
    assert got["percent"] == pytest.approx(0.75) and got["location"] is None


def test_auto_ebook_save_updates_audio(both):
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.10)
    got = reader.get_progress(audio, uid)
    assert got["file_id"] == ids[0] and got["position"] == pytest.approx(720.0) and got["percent"] == pytest.approx(0.10)


def test_auto_within_tolerance_keeps_other_position(both):
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.10)
    reader.set_progress(w, audio, uid, file_id=ids[0], position=800.0, location=None, percent=None)  # 0.111
    assert reader.get_progress(ebook, uid)["location"] == "epubcfi(/6/2)"


def test_auto_missing_durations_no_sync_no_error(both):
    c, h, w, ebook, audio, ids, uid = both
    with db.tx() as conn:
        conn.execute("UPDATE media_files SET duration_seconds=NULL WHERE asset_id=?", (audio,))
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.5)
    assert reader.get_progress(audio, uid) is None
    reader.set_progress(w, audio, uid, file_id=ids[0], position=10.0, location=None, percent=None)
    assert reader.get_progress(ebook, uid)["percent"] == pytest.approx(0.5)


def test_auto_never_overwrites_newer_other_side(both):
    c, h, w, ebook, audio, ids, uid = both
    import time
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.80,
                        client_updated_at=time.time())
    reader.set_progress(w, audio, uid, file_id=ids[0], position=100.0, location=None, percent=0.05,
                        client_updated_at=time.time() - 1000)
    got = reader.get_progress(ebook, uid)
    assert got["percent"] == pytest.approx(0.80) and got["location"] == "epubcfi(/6/2)"


def test_drag_back_from_a_mirrored_place_is_not_refused_948(both):
    """#948: the ebook mirror put the audiobook far ahead; a listener on the web dragging back must keep the drag."""
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.60, device_id="epub-device")
    assert reader.get_progress(audio, uid)["device_id"] == "whispersync"
    r = reader.set_progress(w, audio, uid, file_id=ids[0], position=16.0, location=None, percent=0.002, device_id="web-1")
    assert r["applied"] is True and reader.get_progress(audio, uid)["position"] == pytest.approx(16.0)


def test_web_player_marks_a_seek_so_the_guard_skips_it_948():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "app" / "static" / "consume.js").read_text()
    assert "on('seeked', () => { trackPlace(); player.saver.queue({ ...snapshot(), seek: true }" in js
    assert "latest.seek && !stamped.seek" in js


def test_audio_start_report_never_pulls_the_ebook_back_948(both):
    """#948: the app opens the audiobook and reports ~0 from another device; the ebook at 40% must stay."""
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.40, device_id="epub-device")
    reader.set_progress(w, audio, uid, file_id=ids[0], position=3.0, location=None, percent=None, device_id="ios-1")
    assert reader.get_progress(ebook, uid)["percent"] == pytest.approx(0.40)
    reader.set_progress(w, audio, uid, file_id=ids[0], position=3.0, location=None, percent=None, device_id="ios-1", seek=True)
    assert reader.get_progress(ebook, uid)["percent"] == pytest.approx(0.0008, abs=0.001)
