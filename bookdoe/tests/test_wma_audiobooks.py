"""WMA audiobooks: the scanner sees them and they can be adopted (format 'wma'), but they are not offered for playback,
a managed build in as_is mode refuses them and preferred mode plans a conversion. Needs ffmpeg with a WMA encoder."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app import db
from app.services import assetformats, convert_audio, importer, managedbuild as mb, reader, scanner

import conv_fixtures as cf
import mb_fixtures as F


def _have_wma_encoder() -> bool:
    if not cf.HAVE_FFMPEG:
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return "wmav2" in out


needs_wma = pytest.mark.skipif(not _have_wma_encoder(), reason="ffmpeg with a WMA encoder not installed")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(mb, "RETRY_BACKOFF_SECONDS", 0.0)
    mb.reset_capability_cache()


def _wma(path, **kw):
    return cf.make_audio(path, codec_args=["-c:a", "wmav2", "-b:a", "64k"], **kw)


def test_wma_is_an_audio_file_for_scan_import_and_verify_but_not_playable():
    assert ".wma" in scanner.AUDIO_EXTS and ".wma" in scanner.MEDIA_EXTS
    assert scanner.kind_for_path(Path("x/Ch 1.wma")) == "audiobook"
    assert ".wma" in convert_audio.AUDIO_SOURCE_EXTS
    assert ".wma" not in reader.PLAYABLE_AUDIO_EXTS
    assert "wma" not in assetformats.PLAYABLE_AUDIO
    assert "wma" not in (db.json_load(db.one("SELECT config_json FROM profiles WHERE media_kind='audiobook' AND is_default=1")["config_json"], {})
                         .get("preferred_formats") or [])


def test_importer_lists_wma_files_of_an_audiobook(tmp_path):
    (tmp_path / "01.wma").write_bytes(b"x" * 10)
    (tmp_path / "02.txt").write_bytes(b"x")
    assert [p.name for p in importer.discover_download_files(str(tmp_path), "audiobook")] == ["01.wma"]


@needs_wma
def test_wma_is_scanned_with_its_tags_and_adopted_as_format_wma(tmp_path):
    folder = tmp_path / "Magic Tree House" / "Book"
    p = _wma(folder / "01.wma", title="Book Ch 1", track=7)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(p), "-c", "copy", "-metadata", "artist=Magic Tree House",
                    "-metadata", "album=Magic Tree House", str(folder / "02.wma")], check=True)
    p.unlink()
    p = folder / "02.wma"
    rid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO root_folders(id,name,path,media_kind,management_mode,created_at,updated_at) VALUES (?,?,?,'audiobook','adopt',?,?)",
                  (rid, "Audio", str(tmp_path), t, t))
    result = scanner.scan_root(rid)
    assert db.one("SELECT files_seen FROM scan_runs WHERE root_folder_id=?", (rid,))["files_seen"] == 1
    cand = db.one("SELECT * FROM scan_candidates WHERE path=?", (str(p),))
    assert cand and cand["media_kind"] == "audiobook"
    d = db.json_load(cand["detected_json"], {})
    assert d["extension"] == "wma" and d["title"] == "Book Ch 1" and d["authors"] == ["Magic Tree House"]
    assert d["embedded_tags"]["album"] == "Magic Tree House" and str(d["embedded_tags"]["track"]) == "7"
    wid, _ = F_work()
    asset_id = scanner.adopt_candidate(cand["id"], work_id=wid)
    a = db.one("SELECT * FROM media_assets WHERE id=?", (asset_id,))
    assert a["format"] == "wma" and a["status"] == "owned"


def F_work():
    wid, eid, t = db.uid(), db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,metadata_status,added_at,updated_at) VALUES (?,?,?,'resolved',?,?)", (wid, "Book", "Book", t, t))
        c.execute("INSERT INTO editions(id,work_id,title,created_at,updated_at) VALUES (?,?,?,?,?)", (eid, wid, "Book", t, t))
    return wid, eid


def test_as_is_build_refuses_a_wma_book_with_a_clear_reason(tmp_path):
    lib = F.library(tmp_path)
    w, a, paths = F.audioset(lib, "Wma Book", "Some Author", n=2, ext="wma")
    plan = mb.create_plan({"mode": "as_is"})
    items = mb.list_items(plan["plan_id"])["items"]
    assert items and {i["action"] for i in items} == {"skip"}
    assert {i["skip_code"] for i in items} == {"wma_as_is"}
    assert "WMA cannot be copied as is" in items[0]["skip_reason"] and "preferred" in items[0]["skip_reason"]
    assert plan["summary"]["by_action"].get("copy_as_is") is None


@needs_wma
def test_preferred_build_plans_a_conversion_of_a_wma_book(tmp_path):
    lib = F.library(tmp_path)
    files = [_wma(lib["audiobooks"]["path"] / "Some Author" / "Wma Book" / f"{i:02d}.wma", title=f"Ch {i}", track=i) for i in (1, 2)]
    cf.add_book(lib["audiobooks"], "Wma Book", "Some Author", "audiobook", files)
    with db.tx() as c:
        c.execute("UPDATE media_files SET adopted=1, managed=0")
    plan = mb.create_plan({})
    items = mb.list_items(plan["plan_id"])["items"]
    assert [i["action"] for i in items] == ["convert"] and items[0]["dest_path"].endswith("Wma Book.m4b")
