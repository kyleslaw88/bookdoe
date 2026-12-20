"""OPDS routes apply the same gate as require_user: a pending account and a device
token are refused (403); an adult session still reads the catalog."""
import base64
import dataclasses

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app.config import settings as base_settings

import helpers
from test_player_api import _root, pair, player_api

app = main_module.app


@pytest.fixture
def world(monkeypatch, tmp_path):
    replaced = dataclasses.replace(base_settings, auth_mode="local", public_url="http://books.example.test")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    monkeypatch.setattr(player_api, "settings", replaced)
    player_api._pair_hits.clear()
    with TestClient(app) as admin:
        r = admin.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-ada-password"})
        ah = {"X-CSRF-Token": r.json()["csrf"]}
        for name, kind in (("jane", "adult"), ("newbie", "pending")):
            r = admin.post("/api/v1/users", json={"username": name, "password": f"a-very-long-{name}-password", "account_type": kind}, headers=ah)
            assert r.status_code == 201, r.text
        from app.services import migration
        work = migration._find_or_create_stub({"title": "Book", "author": "A", "identifiers": {}})
        aid = helpers.own(work)
        _root(tmp_path, "ebook")
        path = tmp_path / "book.epub"
        path.write_bytes(b"PK\x03\x04 data")
        file_id = db.uid()
        with db.tx() as conn:
            conn.execute("INSERT INTO media_files(id,asset_id,path,size_bytes,embedded_json,adopted,managed,missing,discovered_at) VALUES (?,?,?,?, '{}',1,0,0,?)",
                         (file_id, aid, str(path), path.stat().st_size, db.now()))
        sessions = {}
        for name in ("jane", "newbie"):
            c = TestClient(app)
            r = c.post("/api/v1/auth/login", json={"username": name, "password": f"a-very-long-{name}-password"})
            assert r.status_code == 200, r.text
            sessions[name] = (c, {"X-CSRF-Token": r.json()["csrf"]})
        dev, _, _ = pair(*sessions["jane"])
        yield {"adult": sessions["jane"][0], "pending": sessions["newbie"][0], "device": dev, "file_id": file_id}


def _paths(fid):
    return ["/opds/v1/catalog.xml", "/opds/v2/catalog.json", f"/opds/files/{fid}", "/opds", "/opds/navigation/author",
            "/opds/publications", "/opds/search?q=book"]


def test_pending_session_is_refused_on_every_opds_route(world):
    for p in _paths(world["file_id"]):
        assert world["pending"].get(p).status_code == 403, p


def test_pending_basic_auth_is_refused(world):
    tok = base64.b64encode(b"newbie:a-very-long-newbie-password").decode()
    for p in _paths(world["file_id"]):
        r = TestClient(app).get(p, headers={"Authorization": f"Basic {tok}"})
        assert r.status_code == 403, p


def test_device_token_is_refused_on_every_opds_route(world):
    for p in _paths(world["file_id"]):
        assert world["device"].get(p).status_code == 403, p


def test_adult_session_still_reads_opds(world):
    for p in _paths(world["file_id"]):
        assert world["adult"].get(p).status_code == 200, p


def test_anonymous_request_is_still_401_on_every_opds_route(world):
    for p in _paths(world["file_id"]):
        assert TestClient(app).get(p).status_code == 401, p
