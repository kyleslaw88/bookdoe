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


def test_plan_needs_both_formats(family):
    c, h = family["jane"]; w, _, _ = family["adult"]
    r = c.get(f"{BASE}/library/{w}/whispersync")
    assert r.status_code == 200 and r.json()["available"] is False and r.json()["leader"] is None
    assert c.post(f"{BASE}/library/{w}/whispersync", headers=h).status_code == 409


def test_audio_leads_ebook_follows_by_percent(both):
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, audio, uid, file_id=ids[1], position=1800.0, location=None, percent=0.75, client_updated_at=None)
    p = c.get(f"{BASE}/library/{w}/whispersync").json()
    assert p["leader"] is None and p["ebook"] is None and p["in_sync"] is None
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.10)
    # the ebook is the newer write, so it leads and the audiobook is placed in track 1, 0.1 * 7200 s in
    p = c.get(f"{BASE}/library/{w}/whispersync").json()
    assert p["leader"] == "ebook" and p["in_sync"] is False
    assert p["target"]["file_id"] == ids[0] and p["target"]["position"] == pytest.approx(720.0)
    r = c.post(f"{BASE}/library/{w}/whispersync", headers=h)
    assert r.status_code == 200 and r.json()["applied"] is True
    got = reader.get_progress(audio, uid)
    assert got["file_id"] == ids[0] and got["position"] == pytest.approx(720.0) and got["percent"] == pytest.approx(0.10)


def test_ebook_follows_audio_across_tracks(both):
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="epubcfi(/6/2)", percent=0.10)
    reader.set_progress(w, audio, uid, file_id=ids[1], position=1800.0, location=None, percent=None)
    p = c.get(f"{BASE}/library/{w}/whispersync").json()
    assert p["audiobook"]["percent"] == pytest.approx(0.75) and p["leader"] == "audiobook"
    assert c.post(f"{BASE}/library/{w}/whispersync", headers=h).json()["applied"] is True
    assert reader.get_progress(ebook, uid)["percent"] == pytest.approx(0.75)


def test_within_tolerance_is_left_alone(both):
    c, h, w, ebook, audio, ids, uid = both
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="x", percent=0.50)
    reader.set_progress(w, audio, uid, file_id=ids[0], position=3672.0, location=None, percent=0.51)
    p = c.get(f"{BASE}/library/{w}/whispersync").json()
    assert p["in_sync"] is True and p["target"] is None
    r = c.post(f"{BASE}/library/{w}/whispersync", headers=h).json()
    assert r["applied"] is False and reader.get_progress(ebook, uid)["percent"] == 0.50
    assert whispersync.TOLERANCE == 0.02


def test_unknown_or_hidden_work_and_other_accounts(family, both):
    c, h, w, ebook, audio, ids, uid = both
    assert c.get(f"{BASE}/library/nope/whispersync").status_code == 404
    kids_work = family["kids"][0]
    owen, oh = family["owen"]
    assert owen.get(f"{BASE}/library/{w}/whispersync").status_code == 404
    assert owen.post(f"{BASE}/library/{kids_work}/whispersync", headers=oh).status_code == 409
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="x", percent=0.3)
    # another account's view of a work it may see is its own: jane's position does not leak
    assert c.get(f"{BASE}/library/{w}/whispersync").json()["ebook"]["percent"] == 0.3


def test_audio_without_durations_cannot_be_placed(both):
    c, h, w, ebook, audio, ids, uid = both
    with db.tx() as conn:
        conn.execute("UPDATE media_files SET duration_seconds=NULL WHERE asset_id=?", (audio,))
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="x", percent=0.4)
    reader.set_progress(w, audio, uid, file_id=ids[0], position=0.0, location=None, percent=0.0)
    reader.set_progress(w, ebook, uid, file_id=None, position=None, location="x", percent=0.4)
    assert c.post(f"{BASE}/library/{w}/whispersync", headers=h).status_code == 409
