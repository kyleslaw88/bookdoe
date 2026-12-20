"""Audiobookshelf compatibility API, libraries and library items (#212).

Fixtures: a multipart audiobook (three mp3 parts, played by part number, not by name) and a single-file m4b
with embedded chapters (ffprobe is replaced by its parsed answer, as in test_player_api.py), plus an ebook-only
work that must never be listed. The router is mounted on its own app here: main.py only mounts it when
BOOKDOE_COMPAT_ABS is on.
"""
import base64
import dataclasses
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import abs_compat_api, auth as auth_module, db
from app import main as main_module
from app.config import settings as base_settings
from app.services import covers, reader, tagging

M4B_CHAPTERS = [{"index": 0, "title": "Opening Credits", "start": 0.0, "end": 30.0},
                {"index": 1, "title": "Chapter One", "start": 30.0, "end": 1800.0},
                {"index": 2, "title": "Chapter Two", "start": 1800.0, "end": 3600.0}]


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(abs_compat_api.router)
    return TestClient(app)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _person(conn, name, role_rows, work_id, role, ord_=0, sort_name=None):
    cid = db.uid()
    conn.execute("INSERT INTO contributors(id,name,sort_name,created_at,updated_at) VALUES (?,?,?,1,1)", (cid, name, sort_name))
    conn.execute("INSERT INTO work_contributors(work_id,contributor_id,role,ord) VALUES (?,?,?,?)", (work_id, cid, role, ord_))
    role_rows[name] = cid
    return cid


def _work(conn, title, *, sort_title=None, description=None, year=None, added=1.0):
    wid = db.uid()
    conn.execute("INSERT INTO works(id,title,sort_title,description,first_publish_date,added_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                 (wid, title, sort_title, description, year, added, added))
    return wid


def _asset(conn, work_id, kind, fmt, *, edition_id=None, narrators="[]", added=1.0, derived_from=None):
    aid = db.uid()
    conn.execute("INSERT INTO media_assets(id,work_id,edition_id,kind,format,status,narrator_json,added_at,updated_at,derived_from_asset_id) "
                 "VALUES (?,?,?,?,?,'owned',?,?,?,?)", (aid, work_id, edition_id, kind, fmt, narrators, added, added, derived_from))
    return aid


def _file(conn, root: Path, asset_id, name, *, part=None, duration=None, tags="{}"):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * 1000)
    fid = db.uid()
    conn.execute("INSERT INTO media_files(id,asset_id,path,part_number,size_bytes,duration_seconds,embedded_json,adopted,discovered_at) "
                 "VALUES (?,?,?,?,?,?,?,1,1)", (fid, asset_id, str(p), part, 1000, duration, tags))
    return fid


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "_ffprobe_chapters", lambda path: M4B_CHAPTERS if str(path).endswith(".m4b") else [])
    root = tmp_path / "audiobooks"
    people: dict[str, str] = {}
    with db.tx() as conn:
        conn.execute("INSERT INTO root_folders(id,name,path,media_kind,created_at,updated_at) VALUES (?,?,?,'audiobook',1,1)",
                     (db.uid(), "Audiobooks", str(root)))
        # Multipart: three mp3 parts whose file names sort the wrong way; the part numbers give the order.
        multi = _work(conn, "The Long Way", sort_title="long way", description="A long road.", year="2014-07-01", added=10.0)
        _person(conn, "Becky Chambers", people, multi, "author", sort_name="Chambers, Becky")
        _person(conn, "Rachel Dulude", people, multi, "narrator")
        ser = db.uid()
        conn.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,1,1)", (ser, "Wayfarers"))
        conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (multi, ser, "1"))
        conn.execute("INSERT INTO work_audience_signals(work_id,provider,kind,value,fetched_at) VALUES (?,?,?,?,1)", (multi, "gb", "category", "Science Fiction"))
        conn.execute("INSERT INTO work_audience_signals(work_id,provider,kind,value,fetched_at) VALUES (?,?,?,?,1)", (multi, "ol", "category", "Space Opera"))
        ed = db.uid()
        conn.execute("INSERT INTO editions(id,work_id,publisher,release_date,language,created_at,updated_at) VALUES (?,?,?,?,?,1,1)",
                     (ed, multi, "Audible Studios", "2015-08-13", "en"))
        multi_a = _asset(conn, multi, "audiobook", "mp3", edition_id=ed, added=10.0)
        multi_f = [_file(conn, root, multi_a, "Long Way/b-part.mp3", part=1, duration=1000),
                   _file(conn, root, multi_a, "Long Way/c-part.mp3", part=2, duration=1200),
                   _file(conn, root, multi_a, "Long Way/a-part.mp3", part=3, duration=800)]
        # Single-file m4b with chapters.
        single = _work(conn, "A Closed and Common Orbit", sort_title="closed and common orbit", year="2016", added=20.0)
        conn.execute("INSERT INTO work_contributors(work_id,contributor_id,role,ord) VALUES (?,?,'author',0)", (single, people["Becky Chambers"]))
        _person(conn, "Guest Writer", people, single, "author", 1)
        conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (single, ser, "2"))
        single_a = _asset(conn, single, "audiobook", "m4b", narrators='["Patricia Rodriguez"]', added=20.0)
        single_f = _file(conn, root, single_a, "Orbit/Orbit.m4b", duration=3600,
                         tags='{"embedded_tags": {"genre": "Fiction; Audiobook"}}')
        # Ebook-only work: never an item.
        ebook = _work(conn, "Paper Only", added=30.0)
        _person(conn, "Someone Else", people, ebook, "author")
        ebook_a = _asset(conn, ebook, "ebook", "epub", added=30.0)
        _file(conn, tmp_path / "ebooks", ebook_a, "paper.epub")
    return {"multi": multi, "multi_asset": multi_a, "multi_files": multi_f, "single": single, "single_asset": single_a,
            "single_file": single_f, "ebook": ebook, "ebook_asset": ebook_a, "series": ser, "people": people, "root": root}


def _items(c, **params):
    r = c.get(f"/api/libraries/{abs_compat_api.LIBRARY_ID}/items", params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ---------- libraries ----------
def test_libraries_listing_has_one_book_library(lib):
    c = _client()
    body = c.get("/api/libraries").json()
    assert [(x["id"], x["name"], x["mediaType"]) for x in body["libraries"]] == [(abs_compat_api.LIBRARY_ID, "Audiobooks", "book")]
    one = c.get(f"/api/libraries/{abs_compat_api.LIBRARY_ID}").json()
    assert one["id"] == abs_compat_api.LIBRARY_ID and one["folders"][0]["libraryId"] == abs_compat_api.LIBRARY_ID
    assert c.get("/api/libraries/nope").status_code == 404
    assert c.get("/api/libraries/nope/items").status_code == 404


def test_ebook_only_works_are_not_listed(lib):
    c = _client()
    body = _items(c)
    assert body["total"] == 2
    assert {i["id"] for i in body["results"]} == {lib["multi_asset"], lib["single_asset"]}
    assert all(i["mediaType"] == "book" for i in body["results"])
    assert c.get(f"/api/items/{lib['ebook_asset']}").status_code == 404
    assert c.get(f"/api/items/{lib['ebook']}").status_code == 404     # a work id is not an item id


def test_one_asset_is_one_item_and_a_multipart_book_is_one_item(lib):
    body = _items(_client(), minified=1)
    multi = next(i for i in body["results"] if i["id"] == lib["multi_asset"])
    assert multi["numFiles"] == 3 and multi["media"]["numTracks"] == 3 and multi["isFile"] is False
    single = next(i for i in body["results"] if i["id"] == lib["single_asset"])
    assert single["numFiles"] == 1 and single["isFile"] is True
    full = _items(_client())["results"]
    assert {i["id"]: len(i["media"]["audioFiles"]) for i in full} == {lib["multi_asset"]: 3, lib["single_asset"]: 1}


# ---------- paging, sorting, filtering ----------
def test_paging(lib):
    c = _client()
    first = _items(c, limit=1, page=0, sort="media.metadata.title")
    second = _items(c, limit=1, page=1, sort="media.metadata.title")
    past = _items(c, limit=1, page=2, sort="media.metadata.title")
    assert first["total"] == second["total"] == 2 and first["limit"] == 1 and second["page"] == 1
    assert [i["media"]["metadata"]["title"] for i in first["results"] + second["results"]] == ["A Closed and Common Orbit", "The Long Way"]
    assert past["results"] == [] and past["total"] == 2


def test_sorting(lib):
    c = _client()
    titles = lambda body: [i["media"]["metadata"]["title"] for i in body["results"]]
    # Sort title ("long way") beats the display title ("The Long Way").
    assert titles(_items(c, sort="media.metadata.title")) == ["A Closed and Common Orbit", "The Long Way"]
    assert titles(_items(c, sort="media.metadata.title", desc=1)) == ["The Long Way", "A Closed and Common Orbit"]
    assert titles(_items(c, sort="addedAt", desc=1)) == ["A Closed and Common Orbit", "The Long Way"]
    assert titles(_items(c, sort="media.duration")) == ["The Long Way", "A Closed and Common Orbit"]   # 3000 s < 3600 s
    assert titles(_items(c, sort="media.metadata.publishedYear")) == ["The Long Way", "A Closed and Common Orbit"]  # 2015 < 2016
    assert titles(_items(c, sort="media.metadata.narratorName")) == ["A Closed and Common Orbit", "The Long Way"]  # Patricia < Rachel
    assert _items(c, sort="media.metadata.title", desc=1)["sortDesc"] is True


def test_filtering(lib):
    c = _client()
    ids = lambda body: {i["id"] for i in body["results"]}
    both = {lib["multi_asset"], lib["single_asset"]}
    assert ids(_items(c, filter="authors." + _b64(lib["people"]["Becky Chambers"]))) == both
    assert ids(_items(c, filter="authors." + _b64(lib["people"]["Guest Writer"]))) == {lib["single_asset"]}
    assert ids(_items(c, filter="series." + _b64(lib["series"]))) == both
    assert ids(_items(c, filter="narrators." + _b64("Patricia Rodriguez"))) == {lib["single_asset"]}
    assert ids(_items(c, filter="narrators." + _b64("Rachel Dulude"))) == {lib["multi_asset"]}
    assert ids(_items(c, filter="genres." + _b64("Space Opera"))) == {lib["multi_asset"]}
    assert ids(_items(c, filter="genres." + _b64("Fiction"))) == {lib["single_asset"]}
    assert ids(_items(c, filter="languages." + _b64("en"))) == {lib["multi_asset"]}
    filtered = _items(c, filter="authors." + _b64("no-such-author"))
    assert filtered["total"] == 0 and filtered["filterBy"].startswith("authors.")
    assert c.get(f"/api/libraries/{abs_compat_api.LIBRARY_ID}/items", params={"filter": "progress.ZmluaXNoZWQ="}).status_code == 400
    assert c.get(f"/api/libraries/{abs_compat_api.LIBRARY_ID}/items", params={"filter": "authors.***"}).status_code == 400


# ---------- item detail ----------
def test_expanded_multipart_item(lib):
    body = _client().get(f"/api/items/{lib['multi_asset']}", params={"expanded": 1}).json()
    m = body["media"]["metadata"]
    assert body["id"] == lib["multi_asset"] and body["libraryId"] == abs_compat_api.LIBRARY_ID
    assert m["title"] == "The Long Way"
    assert [a["name"] for a in m["authors"]] == ["Becky Chambers"] and m["authorName"] == "Becky Chambers"
    assert m["narrators"] == ["Rachel Dulude"]                       # from the narrator contributor
    assert m["series"] == [{"id": lib["series"], "name": "Wayfarers", "sequence": "1"}] and m["seriesName"] == "Wayfarers #1"
    assert m["description"] == "A long road."
    assert m["genres"] == ["Science Fiction", "Space Opera"]
    assert m["publishedYear"] == "2015" and m["publisher"] == "Audible Studios"   # the edition's release, not the first publish
    tracks = body["media"]["tracks"]
    # Ordered by part number although the file names sort c, a, b.
    assert [t["contentUrl"] for t in tracks] == [f"/api/items/{lib['multi_asset']}/file/{f}" for f in lib["multi_files"]]
    assert [(t["index"], t["startOffset"], t["duration"]) for t in tracks] == [(1, 0.0, 1000.0), (2, 1000.0, 1200.0), (3, 2200.0, 800.0)]
    assert all(t["mimeType"] == "audio/mpeg" for t in tracks)
    assert body["media"]["duration"] == 3000.0
    assert [(c["start"], c["end"]) for c in body["media"]["chapters"]] == [(0.0, 1000.0), (1000.0, 2200.0), (2200.0, 3000.0)]
    assert [a["ino"] for a in body["media"]["audioFiles"]] == lib["multi_files"]
    assert str(lib["root"]) not in str(body) and "part.mp3" not in str(body)   # no filesystem path or raw file name


def test_expanded_single_file_m4b_item(lib):
    body = _client().get(f"/api/items/{lib['single_asset']}", params={"expanded": 1}).json()
    media = body["media"]
    assert media["metadata"]["narrators"] == ["Patricia Rodriguez"]          # the asset's narrator list wins
    assert [a["name"] for a in media["metadata"]["authors"]] == ["Becky Chambers", "Guest Writer"]
    assert media["metadata"]["authorName"] == "Becky Chambers, Guest Writer"
    assert media["metadata"]["series"][0]["sequence"] == "2"
    assert media["metadata"]["publishedYear"] == "2016"
    assert media["metadata"]["genres"] == ["Fiction", "Audiobook"]           # embedded genre tag, no stored categories
    assert media["duration"] == 3600.0
    assert [(t["index"], t["startOffset"], t["duration"], t["mimeType"]) for t in media["tracks"]] == [(1, 0.0, 3600.0, "audio/mp4")]
    assert [(c["id"], c["title"], c["start"], c["end"]) for c in media["chapters"]] == [
        (0, "Opening Credits", 0.0, 30.0), (1, "Chapter One", 30.0, 1800.0), (2, "Chapter Two", 1800.0, 3600.0)]


def test_unexpanded_item_has_no_tracks(lib):
    body = _client().get(f"/api/items/{lib['single_asset']}").json()
    assert "tracks" not in body["media"] and body["media"]["audioFiles"] and body["media"]["chapters"]
    assert "authorName" not in body["media"]["metadata"]


# ---------- ids and cover ----------
def test_ids_are_stable_across_restarts(lib):
    before = _items(_client())
    # A literal, so changing how the library id is made fails here: clients have it stored.
    assert abs_compat_api.LIBRARY_ID == "ab81e008-8c50-59ac-b7a6-246a41c0b536"
    # A "restart": the module is thrown away and rebuilt (db.session opens a fresh connection per call already).
    reloaded = importlib.reload(abs_compat_api)
    assert reloaded.LIBRARY_ID == "ab81e008-8c50-59ac-b7a6-246a41c0b536"
    app = FastAPI(); app.include_router(reloaded.router)
    after = TestClient(app).get(f"/api/libraries/{reloaded.LIBRARY_ID}/items").json()
    assert [i["id"] for i in before["results"]] == [i["id"] for i in after["results"]]
    assert {i["id"] for i in after["results"]} == {lib["multi_asset"], lib["single_asset"]}   # the stored asset ids


def test_cover_serves_bookdoe_cover(lib):
    c = _client()
    jpeg = b"\xff\xd8\xff\xe0" + b"cover-bytes" * 10
    covers.cover_file(lib["single"]).write_bytes(jpeg)
    with db.tx() as conn:
        conn.execute("INSERT INTO cover_cache(work_id,status,content_type,size_bytes,updated_at) VALUES (?,'cached','image/jpeg',?,1)",
                     (lib["single"], len(jpeg)))
    item = c.get(f"/api/items/{lib['single_asset']}").json()
    assert item["media"]["coverPath"] == f"/api/items/{lib['single_asset']}/cover"
    r = c.get(f"/api/items/{lib['single_asset']}/cover")
    assert r.status_code == 200 and r.content == jpeg and r.headers["content-type"] == "image/jpeg"
    assert c.get(f"/api/items/{lib['multi_asset']}/cover").status_code == 404     # no cover cached for it
    assert c.get(f"/api/items/{lib['multi_asset']}").json()["media"]["coverPath"] is None
    assert c.get(f"/api/items/{lib['ebook_asset']}/cover").status_code == 404


# ---------- access ----------
def test_kids_see_only_their_shelf(lib):
    app = FastAPI(); app.include_router(abs_compat_api.router)
    app.dependency_overrides[auth_module.require_user] = lambda: {"id": "kid-1", "username": "kid", "access_scope": "kids", "is_admin": False}
    c = TestClient(app)
    assert _items(c)["total"] == 0
    assert c.get(f"/api/items/{lib['multi_asset']}").status_code == 404
    tagging.add_tag(lib["single"], tagging.kids_tag_id())
    assert {i["id"] for i in _items(c)["results"]} == {lib["single_asset"]}


def test_unauthenticated_request_reveals_nothing(lib, monkeypatch):
    monkeypatch.setattr(auth_module, "settings", dataclasses.replace(base_settings, auth_mode="local"))
    c = _client()
    for path in ("/api/libraries", f"/api/libraries/{abs_compat_api.LIBRARY_ID}/items", f"/api/items/{lib['multi_asset']}",
                 f"/api/items/{lib['single_asset']}/cover"):
        r = c.get(path)
        assert r.status_code == 401 and "Long Way" not in r.text


def test_derived_copy_hidden_unless_offered(lib):
    with db.tx() as conn:
        copy = _asset(conn, lib["single"], "audiobook", "mp3", derived_from=lib["single_asset"], added=40.0)
        _file(conn, lib["root"], copy, "Orbit/Orbit.mp3", duration=3600)
    c = _client()
    assert {i["id"] for i in _items(c)["results"]} == {lib["multi_asset"], lib["single_asset"]}
    with db.tx() as conn:
        conn.execute("UPDATE works SET offer_derived_to_legacy_clients=1 WHERE id=?", (lib["single"],))
    assert {i["id"] for i in _items(c)["results"]} == {lib["multi_asset"], copy}


# ---------- mounting ----------
def test_routes_not_mounted_by_default():
    assert not base_settings.compat_abs
    paths = main_module.app.openapi()["paths"]
    assert "/api/player/v1/library" in paths                     # the listing below sees included routers
    assert not [p for p in paths if p.startswith(("/api/libraries", "/api/items"))]


def test_routes_mounted_when_enabled(tmp_path):
    env = {**os.environ, "BOOKDOE_COMPAT_ABS": "1", "BOOKDOE_DB_PATH": str(tmp_path / "x.db"), "BOOKDOE_DATA_DIR": str(tmp_path / "d"),
           "BOOKDOE_COVER_DIR": str(tmp_path / "c"), "BOOKDOE_BACKUP_DIR": str(tmp_path / "b")}
    code = "from app import main; print(sorted(p for p in main.app.openapi()['paths'] if p.startswith(('/api/libraries', '/api/items'))))"
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert "/api/libraries/{library_id}/items" in out.stdout and "/api/items/{item_id}/cover" in out.stdout
