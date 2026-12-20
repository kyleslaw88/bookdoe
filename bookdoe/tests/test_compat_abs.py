"""Audiobookshelf-compatible API foundation (#211): the flag, sign-in, compat tokens and their limits.

The contract tests replay tests/fixtures/compat_abs/spike_contract.json, the requests and response fields that the
spike (docs/COMPAT_PLAYERS.md) recorded for the official ABS app, Plappa and ShelfPlayer.
"""
import dataclasses
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import compat_abs, db, legacy
from app import main as main_module
from app.config import settings as base_settings
from app.services import migration

app = main_module.app
P = compat_abs.PREFIX
OLD_ENV_NAME = legacy.OLD_ENV_PREFIX + "COMPAT_ABS"   # the pre-rename name the issue uses
FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "compat_abs" / "spike_contract.json").read_text())
PASSWORD = "a-very-long-admin-password"
SECRET_TITLE = "The Unlisted Secret Audiobook"


@pytest.fixture(autouse=True)
def compat_env(monkeypatch):
    """Local auth, the flag left to the stored setting, and fresh in-memory limits for every test."""
    replaced = dataclasses.replace(base_settings, auth_mode="local")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    for name in (compat_abs.ENV_NAME, OLD_ENV_NAME):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auth_module, "_throttle", {})
    monkeypatch.setattr(compat_abs, "_bad_tokens", {})
    monkeypatch.setattr(compat_abs, "_token_use", {})


@pytest.fixture
def admin():
    """An administrator with a live browser session (and its CSRF header), plus a work the API must never leak."""
    c = TestClient(app)
    r = c.post("/api/v1/auth/setup", json={"username": "ada", "password": PASSWORD})
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = r.json()["csrf"]
    migration._find_or_create_stub({"title": SECRET_TITLE, "author": "Hidden Author", "identifiers": {}})
    return c


@pytest.fixture
def on(admin):
    r = admin.put("/api/v1/settings/compat", json={"abs_enabled": True})
    assert r.status_code == 200 and r.json()["abs_enabled"] is True, r.text
    return admin


def _login(c, username="ada", password=PASSWORD):
    r = c.post(f"{P}/login", json={"username": username, "password": password}, headers={"x-return-tokens": "true"})
    assert r.status_code == 200, r.text
    u = r.json()["user"]
    return u["accessToken"], u["refreshToken"]


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _fill(value, subs):
    if isinstance(value, str):
        for k, v in subs.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, dict):
        return {k: _fill(v, subs) for k, v in value.items()}
    return value


def _field(doc, dotted):
    for part in dotted.split("."):
        assert isinstance(doc, dict) and part in doc, f"missing {dotted}"
        doc = doc[part]
    return doc


# --- The flag ---------------------------------------------------------------------------------------------------------
REQUESTS = [("GET", "/ping"), ("GET", "/status"), ("POST", "/login"), ("POST", "/auth/refresh"), ("POST", "/logout"),
            ("POST", "/api/authorize")]


def _same_as_unmounted(c, method, path):
    """The answer for a compat path equals the answer for the same request to a path nothing was ever mounted on."""
    got = c.request(method, P + path, json={"username": "ada", "password": PASSWORD})
    never = c.request(method, "/compat/never-mounted" + path, json={"username": "ada", "password": PASSWORD})
    assert (got.status_code, got.content) == (never.status_code, never.content), (method, path)
    assert got.status_code in (404, 405)


def test_off_by_default_the_routes_are_not_mounted(admin):
    assert compat_abs.abs_enabled() is False
    assert admin.get("/api/v1/settings/compat").json()["abs_enabled"] is False
    for method, path in REQUESTS:
        _same_as_unmounted(admin, method, path)
    assert db.one("SELECT COUNT(*) n FROM compat_tokens")["n"] == 0   # the login above never ran


def test_settings_toggle_mounts_and_unmounts_under_its_own_prefix(admin):
    assert admin.get(f"{P}/status").status_code == 404
    r = admin.put("/api/v1/settings/compat", json={"abs_enabled": True})
    assert r.json() == {"abs_enabled": True, "abs_env_override": None, "abs_env_name": "BOOKDOE_COMPAT_ABS",
                        "abs_url": main_module.settings.public_url + "/compat/abs"}
    assert admin.get(f"{P}/status").status_code == 200
    assert "serverVersion" not in admin.get("/status").text   # only under the prefix, never at the root
    assert db.one("SELECT 1 FROM history WHERE event_type='settings.compat'")
    admin.put("/api/v1/settings/compat", json={"abs_enabled": False})
    for method, path in REQUESTS:
        _same_as_unmounted(admin, method, path)


def test_settings_toggle_is_admin_only(on):
    with TestClient(app) as anon:
        assert anon.put("/api/v1/settings/compat", json={"abs_enabled": False}).status_code == 401
        assert anon.get("/api/v1/settings/compat").status_code == 401


def test_env_var_decides_and_locks_the_toggle(admin, monkeypatch):
    monkeypatch.setenv(OLD_ENV_NAME, "1")      # the name in the issue, read through legacy.py
    legacy.apply_legacy_env()
    assert compat_abs.env_override() is True   # the fixture's delenv removes the copied name again at teardown
    assert admin.get(f"{P}/ping").json() == {"success": True}
    r = admin.put("/api/v1/settings/compat", json={"abs_enabled": False})
    assert r.status_code == 409 and compat_abs.ENV_NAME in r.json()["detail"]
    assert admin.get("/api/v1/settings/compat").json()["abs_env_override"] is True
    db.set_setting(compat_abs.SETTING_KEY, True)
    monkeypatch.setenv(compat_abs.ENV_NAME, "0")
    assert admin.get(f"{P}/ping").status_code == 404


# --- Contract (fixtures from the spike) ---------------------------------------------------------------------------------
@pytest.mark.parametrize("ex", FIXTURES["exchanges"], ids=lambda e: e["name"])
def test_spike_contract(on, ex):
    access, refresh = _login(on)
    subs = {"username": "ada", "password": PASSWORD, "access": access, "refresh": refresh}
    with TestClient(app) as player:   # a player app: no browser cookie
        r = player.request(ex["method"], P + ex["path"], headers=_fill(ex["headers"], subs),
                           json=_fill(ex["body"], subs) if ex["body"] is not None else None)
    assert r.status_code == ex["status"], r.text
    if "content_type" in ex:
        assert r.headers["content-type"].startswith(ex["content_type"])
    body = r.json()
    for f in ex["fields"]:
        _field(body, f)
    assert r.headers.get("cache-control") == "no-store"


@pytest.mark.parametrize("ex", FIXTURES["unauthenticated"], ids=lambda e: e["name"])
def test_unauthenticated_requests_reveal_no_library_content(on, ex):
    with TestClient(app) as stranger:
        r = stranger.request(ex["method"], P + ex["path"], headers=ex["headers"])
    assert r.status_code == ex["status"], r.text
    assert r.json() == ({"detail": "Unauthorized"} if ex["status"] == 401 else {"detail": "Not Found"})
    assert SECRET_TITLE not in r.text and "ada" not in r.text


def test_public_probes_say_nothing_about_the_library_or_the_version(on):
    with TestClient(app) as stranger:
        status = stranger.get(f"{P}/status").json()
        assert set(status) == {"app", "serverVersion", "isInit", "language", "authMethods", "authFormData"}
        assert status["serverVersion"] == compat_abs.SERVER_VERSION != main_module.__version__
        assert stranger.get(f"{P}/ping").json() == {"success": True}
        bad = stranger.post(f"{P}/login", json={"username": "ada", "password": "wrong-password-here"})
        assert bad.status_code == 401 and bad.json() == {"detail": "Unauthorized"}


# --- Sign-in and tokens -----------------------------------------------------------------------------------------------
def test_login_maps_to_the_bookdoe_account_and_authorize_reads_it_back(on):
    access, refresh = _login(on)
    me = on.get("/api/v1/auth/me").json()["user"]
    with TestClient(app) as player:
        body = player.post(f"{P}/api/authorize", headers=_bearer(access)).json()
    assert body["user"]["id"] == me["id"] and body["user"]["username"] == "ada"
    assert body["user"]["token"] == body["user"]["accessToken"] == access and "refreshToken" not in body["user"]


def test_tokens_are_stored_hashed(on):
    access, refresh = _login(on)
    row = db.one("SELECT * FROM compat_tokens")
    assert row["access_hash"] == hashlib.sha256(access.encode()).hexdigest()
    assert row["refresh_hash"] == hashlib.sha256(refresh.encode()).hexdigest()
    dump = json.dumps(db.all("SELECT * FROM compat_tokens")) + json.dumps(db.all("SELECT * FROM history"))
    assert access not in dump and refresh not in dump
    assert access.startswith("alxabs_") and refresh.startswith("alxabsr_")


def test_compat_tokens_are_scoped_to_the_compat_api(on):
    access, refresh = _login(on)
    with TestClient(app) as player:
        for token in (access, refresh):
            assert player.get("/api/v1/auth/me", headers=_bearer(token)).status_code == 401
            assert player.get("/api/v1/library", headers=_bearer(token)).status_code == 401
            assert player.get("/api/player/v1/library", headers=_bearer(token)).status_code == 401
        assert player.post(f"{P}/api/authorize", headers=_bearer(refresh)).status_code == 401


def test_browser_session_and_device_tokens_are_not_compat_credentials(on):
    assert on.post(f"{P}/api/authorize").status_code == 401          # the admin's session cookie rides along
    uid = on.get("/api/v1/auth/me").json()["user"]["id"]
    device = auth_module.create_device(uid, name="phone")
    raw = device["token"]
    with TestClient(app) as player:
        assert player.post(f"{P}/api/authorize", headers=_bearer(raw)).status_code == 401


def test_refresh_rotates_both_tokens(on):
    access, refresh = _login(on)
    with TestClient(app) as player:
        r = player.post(f"{P}/auth/refresh", headers={"x-refresh-token": refresh})
        new_access, new_refresh = r.json()["user"]["accessToken"], r.json()["user"]["refreshToken"]
        assert {new_access, new_refresh}.isdisjoint({access, refresh})
        assert player.post(f"{P}/auth/refresh", headers={"x-refresh-token": refresh}).status_code == 401
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401
        assert player.post(f"{P}/api/authorize", headers=_bearer(new_access)).status_code == 200


def test_expired_access_token_is_refused_until_refreshed(on):
    access, refresh = _login(on)
    with db.tx() as conn:
        conn.execute("UPDATE compat_tokens SET access_expires_at=?", (db.now() - 1,))
    with TestClient(app) as player:
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401
        new = player.post(f"{P}/auth/refresh", headers={"x-refresh-token": refresh}).json()["user"]["accessToken"]
        assert player.post(f"{P}/api/authorize", headers=_bearer(new)).status_code == 200


def test_pending_account_cannot_sign_in(on):
    r = on.post("/api/v1/users", json={"username": "newbie", "password": "a-very-long-newbie-password", "account_type": "pending"})
    assert r.status_code == 201, r.text
    with TestClient(app) as player:
        r = player.post(f"{P}/login", json={"username": "newbie", "password": "a-very-long-newbie-password"})
    assert r.status_code == 403 and db.one("SELECT COUNT(*) n FROM compat_tokens")["n"] == 0


def test_deactivating_an_account_ends_its_live_sign_in(on):
    uid = on.post("/api/v1/users", json={"username": "reader", "password": "a-very-long-reader-password", "account_type": "adult"}).json()["id"]
    with TestClient(app) as player:
        access, _ = _login(player, "reader", "a-very-long-reader-password")
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 200
        assert on.post(f"/api/v1/users/{uid}/deactivate").status_code == 200
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401
        assert player.post(f"{P}/login", json={"username": "reader", "password": "a-very-long-reader-password"}).status_code == 401


# --- API keys and OIDC app passwords ------------------------------------------------------------------------------------
def _oidc_user_with_key(name="olivia"):
    uid, t = db.uid(), db.now()
    with db.tx() as conn:
        conn.execute("INSERT INTO users(id,username,email,is_admin,auth_source,created_at,updated_at) VALUES (?,?,?,0,'oidc',?,?)",
                     (uid, name, f"{name}@example.com", t, t))
    key_id, raw = auth_module.create_api_key(uid, "Plappa", ["read"], creator_is_admin=False)
    return uid, key_id, raw


def test_api_key_as_bearer_authorizes(on):
    uid, _, raw = _oidc_user_with_key()
    with TestClient(app) as player:
        r = player.post(f"{P}/api/authorize", headers=_bearer(raw))
    assert r.status_code == 200 and r.json()["user"]["id"] == uid


def test_oidc_account_signs_in_with_an_api_key_as_app_password(on):
    uid, key_id, raw = _oidc_user_with_key()
    with TestClient(app) as player:
        assert player.post(f"{P}/login", json={"username": "olivia", "password": "anything-at-all-long"}).status_code == 401
        assert player.post(f"{P}/login", json={"username": "someone-else", "password": raw}).status_code == 401
        access, _ = _login(player, "OLIVIA", raw)
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).json()["user"]["id"] == uid
        row = db.one("SELECT login_method, api_key_id FROM compat_tokens WHERE user_id=?", (uid,))
        assert row == {"login_method": "api_key", "api_key_id": key_id}
        assert auth_module.revoke_api_key(key_id, user_id=None)       # revoking the app password ends its sign-ins
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401


# --- Revocation -------------------------------------------------------------------------------------------------------
def test_signins_are_listed_and_revocable_from_settings(on):
    access, refresh = _login(on)
    items = on.get("/api/v1/compat/abs/tokens").json()["items"]
    assert len(items) == 1 and items[0]["owner"] == "ada" and items[0]["login_method"] == "password"
    assert not {"access_hash", "refresh_hash"} & set(items[0])
    assert on.delete(f"/api/v1/compat/abs/tokens/{items[0]['id']}").status_code == 200
    with TestClient(app) as player:
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401
        assert player.post(f"{P}/auth/refresh", headers={"x-refresh-token": refresh}).status_code == 401
    assert on.get("/api/v1/compat/abs/tokens").json()["items"] == []
    assert on.delete(f"/api/v1/compat/abs/tokens/{items[0]['id']}").status_code == 404


def test_an_adult_sees_and_revokes_only_their_own(on):
    on.post("/api/v1/users", json={"username": "jane", "password": "a-very-long-jane-password", "account_type": "adult"})
    _login(on)
    with TestClient(app) as jane:
        r = jane.post("/api/v1/auth/login", json={"username": "jane", "password": "a-very-long-jane-password"})
        jane.headers["X-CSRF-Token"] = r.json()["csrf"]
        _login(jane, "jane", "a-very-long-jane-password")
        mine = jane.get("/api/v1/compat/abs/tokens").json()["items"]
        assert [i["owner"] for i in mine] == ["jane"]
        assert jane.get("/api/v1/compat/abs/tokens?all=true").status_code == 403
        adas = [i for i in on.get("/api/v1/compat/abs/tokens?all=true").json()["items"] if i["owner"] == "ada"]
        assert jane.delete(f"/api/v1/compat/abs/tokens/{adas[0]['id']}").status_code == 404


def test_logout_revokes_the_signin(on):
    access, refresh = _login(on)
    with TestClient(app) as player:
        assert player.post(f"{P}/logout", headers={"x-refresh-token": refresh}).status_code == 200
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401
        assert player.post(f"{P}/logout", headers={"x-refresh-token": refresh}).status_code == 200   # idempotent


def test_password_change_ends_every_compat_signin(on):
    access, refresh = _login(on)
    with db.tx() as conn:
        auth_module.bump_session_version(conn, db.one("SELECT id FROM users WHERE username='ada'")["id"])
    with TestClient(app) as player:
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 401
        assert player.post(f"{P}/auth/refresh", headers={"x-refresh-token": refresh}).status_code == 401


# --- Rate limits ------------------------------------------------------------------------------------------------------
def test_failed_logins_are_throttled(on):
    with TestClient(app) as player:
        codes = [player.post(f"{P}/login", json={"username": "ada", "password": f"wrong-password-{i}"}).status_code for i in range(6)]
        assert codes == [401] * 5 + [429]
        r = player.post(f"{P}/login", json={"username": "ada", "password": PASSWORD})
        assert r.status_code == 429 and "Retry-After" in r.headers


def test_unknown_tokens_are_throttled_per_client(on, monkeypatch):
    monkeypatch.setattr(compat_abs, "BAD_TOKEN_LIMIT", 3)
    access, _ = _login(on)
    with TestClient(app) as player:
        codes = [player.post(f"{P}/api/authorize", headers=_bearer(f"alxabs_guess{i}")).status_code for i in range(3)]
        assert codes == [401, 401, 401]
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 429
        assert player.post(f"{P}/auth/refresh", headers={"x-refresh-token": "alxabsr_guess"}).status_code == 429
        now = compat_abs._clock()
        monkeypatch.setattr(compat_abs, "_clock", lambda: now + compat_abs.BAD_TOKEN_LOCKOUT + 1)
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 200


def test_each_signin_is_rate_limited(on, monkeypatch):
    monkeypatch.setattr(compat_abs, "TOKEN_RATE", 3)
    access, _ = _login(on)
    with TestClient(app) as player:
        codes = [player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        other, _ = _login(player)                      # another sign-in has its own budget
        assert player.post(f"{P}/api/authorize", headers=_bearer(other)).status_code == 200
        now = compat_abs._clock()
        monkeypatch.setattr(compat_abs, "_clock", lambda: now + compat_abs.TOKEN_WINDOW + 1)
        assert player.post(f"{P}/api/authorize", headers=_bearer(access)).status_code == 200


# --- Surface ----------------------------------------------------------------------------------------------------------
def test_no_admin_or_write_endpoints_are_exposed():
    """The whole compat surface: sign-in and identity only. POSTs are ABS's own sign-in verbs, none writes library data.
    Playback progress (#214) is the one write a later issue may add."""
    surface = sorted((m, r.path) for r in compat_abs.router.routes for m in r.methods)
    assert surface == sorted([
        ("GET", f"{P}/ping"), ("GET", f"{P}/status"), ("POST", f"{P}/login"), ("POST", f"{P}/auth/refresh"),
        ("POST", f"{P}/logout"), ("POST", f"{P}/api/authorize"),
    ])
    assert all("admin" not in path and "upload" not in path for _, path in surface)


def test_an_administrator_is_an_ordinary_user_to_player_apps(on):
    access, _ = _login(on)
    with TestClient(app) as player:
        user = player.post(f"{P}/api/authorize", headers=_bearer(access)).json()["user"]
    assert user["type"] == "user"
    assert not any(user["permissions"][k] for k in ("update", "delete", "upload", "createEreader"))
