"""Multi-user household (issue #443): per-user API keys, progress that never crosses
accounts, an admin key that reads everyone's, per-user settings with defaults, and
deactivation that switches every credential of an account off.
"""
import dataclasses

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app.config import settings as base_settings
from app.services import migration

import helpers

app = main_module.app


def _book(tmp_path, title):
    t = db.now()
    with db.tx() as conn:
        if not conn.execute("SELECT 1 FROM root_folders WHERE path=?", (str(tmp_path),)).fetchone():
            conn.execute("INSERT INTO root_folders(id,name,path,media_kind,management_mode,created_at,updated_at) VALUES (?,?,?,?,'adopt',?,?)",
                         (db.uid(), "Root", str(tmp_path), "ebook", t, t))
    work_id = migration._find_or_create_stub({"title": title, "author": "Author", "identifiers": {}})
    return work_id, helpers.own(work_id, "ebook", "epub")


@pytest.fixture
def household(monkeypatch, tmp_path):
    replaced = dataclasses.replace(base_settings, auth_mode="local")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    with TestClient(app) as admin:
        r = admin.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-admin-password"})
        h = {"X-CSRF-Token": r.json()["csrf"]}
        ids = {"ada": admin.get("/api/v1/auth/me").json()["user"]["id"]}
        for name in ("debora", "sam"):
            r = admin.post("/api/v1/users", json={"username": name, "password": f"a-very-long-{name}-password",
                                                  "display_name": name.title(), "account_type": "adult"}, headers=h)
            ids[name] = r.json()["id"]
        keys = {name: auth_module.create_api_key(uid, f"{name}-key", ["write"], creator_is_admin=False)[1]
                for name, uid in ids.items() if name != "ada"}
        keys["ada"] = auth_module.create_api_key(ids["ada"], "admin-key", ["admin"])[1]
        yield {"admin": admin, "h": h, "ids": ids, "keys": keys, "book": _book(tmp_path, "Shared Book")}


def _bearer(raw):
    return {"Authorization": f"Bearer {raw}"}


def test_user_model_has_id_username_display_name_and_created_at(household):
    cols = {r["name"] for r in db.all("PRAGMA table_info(users)")}
    assert {"id", "username", "display_name", "created_at", "disabled_at"} <= cols
    assert db.one("SELECT 1 FROM migration_steps WHERE version=57")
    row = db.one("SELECT * FROM users WHERE id=?", (household["ids"]["debora"],))
    assert row["username"] == "debora" and row["display_name"] == "Debora" and row["created_at"] > 0


def test_two_users_with_their_own_keys_see_the_library_but_not_each_others_progress(household):
    c, keys = TestClient(app), household["keys"]
    work_id, asset_id = household["book"]
    for name in ("debora", "sam"):
        lib = c.get("/api/v1/library", headers=_bearer(keys[name]))
        assert lib.status_code == 200 and work_id in {w["id"] for w in lib.json()["items"]}
    url = f"/api/v1/library/{work_id}/progress/{asset_id}"
    assert c.put(url, json={"location": "epubcfi(/6/4)", "percent": 0.42}, headers=_bearer(keys["debora"])).status_code == 200

    assert c.get(url, headers=_bearer(keys["debora"])).json()["progress"]["percent"] == 0.42
    assert c.get(url, headers=_bearer(keys["sam"])).json()["progress"] is None
    assert c.get("/api/player/v1/progress", headers=_bearer(keys["sam"])).json()["items"] == []
    assert [i["asset_id"] for i in c.get("/api/player/v1/progress", headers=_bearer(keys["debora"])).json()["items"]] == [asset_id]
    # A user key cannot use the admin route to read someone else's progress.
    assert c.get(f"/api/v1/users/{household['ids']['debora']}/progress", headers=_bearer(keys["sam"])).status_code == 403


def test_admin_key_reads_progress_of_any_user(household):
    c, keys, ids = TestClient(app), household["keys"], household["ids"]
    work_id, asset_id = household["book"]
    url = f"/api/v1/library/{work_id}/progress/{asset_id}"
    c.put(url, json={"location": "a", "percent": 0.25}, headers=_bearer(keys["debora"]))
    c.put(url, json={"location": "b", "percent": 0.75}, headers=_bearer(keys["sam"]))
    for name, pct in (("debora", 0.25), ("sam", 0.75)):
        r = c.get(f"/api/v1/users/{ids[name]}/progress", headers=_bearer(keys["ada"]))
        assert r.status_code == 200
        assert [(i["asset_id"], i["percent"]) for i in r.json()["items"]] == [(asset_id, pct)]
    assert c.get(f"/api/v1/users/{ids['ada']}/progress", headers=_bearer(keys["ada"])).json()["items"] == []
    assert c.get("/api/v1/users/nobody/progress", headers=_bearer(keys["ada"])).status_code == 404
    # The admin key also lists every account.
    assert {"ada", "debora", "sam"} <= {u["username"] for u in c.get("/api/v1/users", headers=_bearer(keys["ada"])).json()["items"]}


def test_create_user_returns_201_with_the_user_object(household):
    r = household["admin"].post("/api/v1/users", json={"username": "boy1", "password": "a-very-long-boy1-password",
                                                       "display_name": "Boy One", "account_type": "kid"}, headers=household["h"])
    assert r.status_code == 201
    body = r.json()
    assert body["username"] == "boy1" and body["display_name"] == "Boy One" and body["account_type"] == "kid"
    assert body["active"] is True and body["disabled_at"] is None and body["id"] and body["created_at"] > 0


def test_deactivating_a_user_stops_their_key_and_login_and_reactivation_restores_it(household):
    admin, h, ids, keys = household["admin"], household["h"], household["ids"], household["keys"]
    c = TestClient(app)
    assert c.get("/api/v1/library", headers=_bearer(keys["sam"])).status_code == 200
    login = TestClient(app)
    assert login.post("/api/v1/auth/login", json={"username": "sam", "password": "a-very-long-sam-password"}).status_code == 200

    r = admin.post(f"/api/v1/users/{ids['sam']}/deactivate", headers=h)
    assert r.status_code == 200 and r.json()["active"] is False and r.json()["disabled_at"]
    assert c.get("/api/v1/library", headers=_bearer(keys["sam"])).status_code == 403
    assert login.get("/api/v1/library").status_code == 401        # the existing session ends too
    assert TestClient(app).post("/api/v1/auth/login", json={"username": "sam", "password": "a-very-long-sam-password"}).status_code == 401
    # Other accounts are untouched, and the list shows who is off.
    assert c.get("/api/v1/library", headers=_bearer(keys["debora"])).status_code == 200
    listed = {u["username"]: u["active"] for u in admin.get("/api/v1/users").json()["items"]}
    assert listed["sam"] is False and listed["debora"] is True

    assert admin.post(f"/api/v1/users/{ids['sam']}/activate", headers=h).json()["active"] is True
    assert c.get("/api/v1/library", headers=_bearer(keys["sam"])).status_code == 200


def test_deactivate_guards(household):
    admin, h, ids, keys = household["admin"], household["h"], household["ids"], household["keys"]
    assert admin.post(f"/api/v1/users/{ids['ada']}/deactivate", headers=h).status_code == 400
    assert admin.post("/api/v1/users/nobody/deactivate", headers=h).status_code == 404
    assert TestClient(app).post(f"/api/v1/users/{ids['sam']}/deactivate", headers=_bearer(keys["debora"])).status_code == 403


def test_settings_defaults_apply_then_custom_values_are_stored_per_user(household):
    c, keys = TestClient(app), household["keys"]
    defaults = {"sort_order": "title", "theme": "system", "language": "en"}
    assert c.get("/api/player/v1/preferences", headers=_bearer(keys["debora"])).json()["ui"] == defaults

    r = c.put("/api/player/v1/preferences", json={"ui": {"theme": "dark", "language": "pt"}}, headers=_bearer(keys["debora"]))
    assert r.status_code == 200
    assert r.json()["ui"] == {"sort_order": "title", "theme": "dark", "language": "pt"}
    assert c.get("/api/player/v1/preferences", headers=_bearer(keys["debora"])).json()["ui"]["theme"] == "dark"
    # Defaults are applied on read, not written into the stored row.
    stored = db.one("SELECT prefs_json FROM user_preferences WHERE user_id=?", (household["ids"]["debora"],))["prefs_json"]
    assert db.json_load(stored, {})["ui"] == {"theme": "dark", "language": "pt"}
    # Sam never chose anything and still gets the defaults.
    assert c.get("/api/player/v1/preferences", headers=_bearer(keys["sam"])).json()["ui"] == defaults


def test_unauthenticated_is_401_and_an_invalid_key_is_403(household):
    c = TestClient(app)
    assert c.get("/api/v1/library").status_code == 401
    assert c.get("/api/player/v1/progress").status_code == 401
    r = c.get("/api/v1/library", headers=_bearer("alex_not-a-real-key"))
    assert r.status_code == 403 and r.json()["detail"] == "Invalid API key"
    assert c.get("/api/player/v1/progress", headers=_bearer("alex_not-a-real-key")).status_code == 403
