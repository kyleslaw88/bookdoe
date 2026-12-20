"""Safe behaviour confirmed by the 2026-12 security review (docs/security-review-2026-12.md, #933).

These pin what the review found to be correct, so a later change cannot quietly undo it:
every non-public route refuses an anonymous caller (also when it forges proxy-identity
headers), the setup wizard closes once an account exists, the OIDC callback needs the
signed state cookie, sign-in redirects stay on this origin, session cookies carry the
right flags, and a device or API-key credential never reaches an administrator route.
"""
from __future__ import annotations

import dataclasses
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app.config import settings as base_settings

app = main_module.app

FORGED = {
    "X-authentik-username": "admin", "X-authentik-email": "admin@example.com", "X-authentik-groups": "bookdoe-admins",
    "Remote-User": "admin", "X-Forwarded-User": "admin", "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1",
    "CF-Connecting-IP": "127.0.0.1", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "localhost",
}

# Routes that are public by design: probes, the sign-in and pairing entry points, the setup wizard
# (closed by its own check, tested below) and the OIDC redirect pair. Everything else under /api or
# /opds must refuse an anonymous caller.
PUBLIC = {
    ("GET", "/api/v1/version"), ("GET", "/api/v1/auth/me"), ("POST", "/api/v1/auth/login"), ("POST", "/api/v1/auth/setup"),
    ("GET", "/api/v1/setup/status"), ("POST", "/api/v1/setup/check"), ("POST", "/api/v1/setup/complete"),
    ("GET", "/api/player/v1/capabilities"), ("POST", "/api/player/v1/auth/login"),
    ("POST", "/api/player/v1/device/code"), ("POST", "/api/player/v1/device/token"),
}


def _set_mode(monkeypatch, **changes):
    replaced = dataclasses.replace(base_settings, **changes)
    for mod in (main_module, auth_module):
        monkeypatch.setattr(mod, "settings", replaced)
    return replaced


@pytest.fixture
def oidc(monkeypatch):
    return _set_mode(monkeypatch, auth_mode="oidc", oidc_issuer="https://idp.example.com/application/o/bookdoe",
                     oidc_client_id="bookdoe", public_url="https://bookdoe.example.com", trusted_proxies="")


@pytest.fixture
def local(monkeypatch):
    return _set_mode(monkeypatch, auth_mode="local", trusted_proxies="")


def _guarded_routes():
    from app import discover_api, player_api, podcast_api, podcast_library_api
    routes = list(app.routes)
    for mod in (player_api, discover_api, podcast_api, podcast_library_api):
        routes += mod.router.routes
    seen = set()
    for r in routes:
        if not isinstance(r, APIRoute) or not (r.path.startswith("/api/") or r.path == "/opds" or r.path.startswith("/opds/")):
            continue
        for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
            if (method, r.path) not in PUBLIC and (method, r.path) not in seen:
                seen.add((method, r.path))
                yield method, r.path


ROUTES = sorted(_guarded_routes())


def test_route_inventory_is_not_trivially_small():
    assert len(ROUTES) > 200, "the sweep found too few routes; the route walk is broken"


@pytest.mark.parametrize("headers", [{}, FORGED], ids=["anonymous", "forged-identity-headers"])
def test_every_non_public_route_refuses_an_anonymous_caller_in_oidc_mode(oidc, headers):
    bad = []
    with TestClient(app, raise_server_exceptions=False) as c:
        for method, path in ROUTES:
            url = re.sub(r"\{[^}]+\}", "x", path)
            r = c.request(method, url, headers=headers, json={} if method in {"POST", "PUT", "PATCH", "DELETE"} else None)
            if r.status_code not in (401, 403):
                bad.append(f"{method} {path} -> {r.status_code}")
    assert not bad, "routes that answered an anonymous caller:\n" + "\n".join(bad)


@pytest.mark.parametrize("mode", ["local", "oidc"])
def test_forged_proxy_identity_headers_are_ignored_outside_proxy_mode(monkeypatch, mode):
    _set_mode(monkeypatch, auth_mode=mode, trusted_proxies="0.0.0.0/0",
              oidc_issuer="https://idp.example.com", oidc_client_id="bookdoe")
    with TestClient(app) as c:
        assert c.get("/api/v1/users", headers=FORGED).status_code == 401
    assert db.one("SELECT COUNT(*) n FROM users")["n"] == 0, "a forged header must not provision an account"


def test_proxy_mode_refuses_forged_identity_when_the_peer_is_not_a_listed_proxy(monkeypatch):
    # TestClient's peer is "testclient", which is not an address: it can never be in the list.
    _set_mode(monkeypatch, auth_mode="proxy", trusted_proxies="10.0.0.0/8")
    with TestClient(app) as c:
        assert c.get("/api/v1/users", headers=FORGED).status_code == 401
    assert db.one("SELECT COUNT(*) n FROM users")["n"] == 0


def test_forwarded_for_does_not_move_the_throttle_key_for_an_unlisted_peer(monkeypatch):
    from fastapi import Request
    _set_mode(monkeypatch, trusted_proxies="")
    req = Request({"type": "http", "method": "POST", "client": ("203.0.113.9", 1), "headers": [(b"x-forwarded-for", b"198.51.100.4")]})
    assert auth_module.client_ip(req) == "203.0.113.9"


def test_setup_wizard_and_first_account_routes_close_once_an_account_exists(local):
    with TestClient(app) as c:
        assert c.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-admin-password"}).status_code == 200
    with TestClient(app) as other:
        assert other.post("/api/v1/auth/setup", json={"username": "evil", "password": "a-very-long-evil-password"}).status_code == 403
        assert other.post("/api/v1/setup/check", json={}).status_code in (403, 422) and \
            other.post("/api/v1/setup/check", json={}).status_code != 200
        assert other.get("/api/v1/setup/status").status_code in (401, 403)
    assert db.one("SELECT COUNT(*) n FROM users")["n"] == 1


def test_setup_is_not_available_in_oidc_mode(oidc):
    with TestClient(app) as c:
        assert c.post("/api/v1/auth/setup", json={"username": "evil", "password": "a-very-long-evil-password"}).status_code == 403


@pytest.mark.parametrize("value", ["//evil.example", "https://evil.example/", "/\\evil.example", "javascript:alert(1)", "evil", "", None, "/" + "a" * 600])
def test_sign_in_redirect_target_never_leaves_the_origin(value):
    assert auth_module.safe_next_path(value) == "/"


def test_sign_in_redirect_keeps_a_local_path():
    assert auth_module.safe_next_path("/manage?tab=jobs") == "/manage?tab=jobs"


def test_oidc_callback_needs_the_signed_state_cookie(oidc):
    with TestClient(app, follow_redirects=False) as c:
        assert c.get("/auth/callback", params={"code": "c", "state": "s"}).status_code == 400
        # a cookie the server did not sign
        c.cookies.set("bookdoe_oidc", "e30.AAAA")
        assert c.get("/auth/callback", params={"code": "c", "state": "s"}).status_code == 400
        # a validly signed cookie, but for another state
        from app.crypto import sign_session
        c.cookies.set("bookdoe_oidc", sign_session({"state": "right", "nonce": "n", "verifier": "v", "next": "/"}, ttl_seconds=60))
        assert c.get("/auth/callback", params={"code": "c", "state": "wrong"}).status_code == 400


def test_oidc_login_redirect_carries_state_nonce_and_pkce_s256(oidc, monkeypatch):
    monkeypatch.setattr(auth_module, "_oidc_config", lambda: {"authorization_endpoint": "https://idp.example.com/authorize"})
    with TestClient(app, follow_redirects=False) as c:
        r = c.get("/auth/login", params={"next": "//evil.example"})
    assert r.status_code == 302
    loc = r.headers["location"]
    for needle in ("state=", "nonce=", "code_challenge=", "code_challenge_method=S256", "response_type=code"):
        assert needle in loc
    assert "HttpOnly" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"] and "samesite=lax" in r.headers["set-cookie"].lower()


def test_session_cookie_flags_and_csrf_over_https(monkeypatch):
    _set_mode(monkeypatch, auth_mode="local", public_url="https://bookdoe.example.com", trusted_proxies="")
    with TestClient(app, base_url="https://bookdoe.example.com") as c:
        r = c.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-admin-password"})
        assert r.status_code == 200
        cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith("__Host-bookdoe_session="))
        low = cookie.lower()
        assert "httponly" in low and "secure" in low and "samesite=lax" in low and "path=/" in low and "domain" not in low
        csrf = r.json()["csrf"]
        # a state-changing request from the cookie alone (no token) is refused; with the token it works
        assert c.post("/api/v1/auth/logout-all", json={}).status_code == 403
        assert c.post("/api/v1/auth/logout-all", json={}, headers={"X-CSRF-Token": "0" * 64}).status_code == 403
        assert c.post("/api/v1/auth/logout-all", json={}, headers={"X-CSRF-Token": csrf}).status_code == 200
        # and the old session is dead afterwards
        assert c.get("/api/v1/users").status_code == 401


def test_a_tampered_or_foreign_session_cookie_is_not_a_session(local):
    from app.crypto import sign_session, verify_session
    good = sign_session({"v": 2, "uid": "anonymous", "sid": "s", "sv": 1}, ttl_seconds=60)
    body, sig = good.split(".")
    assert verify_session(good) is not None
    assert verify_session(body + "." + ("A" * len(sig))) is None
    assert verify_session(good[:-2] + ("AA" if not good.endswith("AA") else "BB")) is None
    with TestClient(app) as c:
        c.cookies.set("bookdoe_session", body + "." + ("A" * len(sig)))
        assert c.get("/api/v1/users").status_code == 401


def test_device_token_and_read_only_api_key_never_reach_administration(local):
    with TestClient(app) as admin:
        r = admin.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-admin-password"})
        h = {"X-CSRF-Token": r.json()["csrf"]}
        uid = db.one("SELECT id FROM users WHERE username='ada'")["id"]
        device = auth_module.create_device(uid, name="phone")["token"]
        _, ro_key = auth_module.create_api_key(uid, "ro", ["read"])
        assert admin.get("/api/v1/users").status_code == 200   # the session itself is an administrator
    with TestClient(app) as c:
        for path in ("/api/v1/users", "/api/v1/system/tools", "/api/v1/auth/api-keys"):
            assert c.get(path, headers={"Authorization": f"Bearer {device}"}).status_code == 403, path
        assert c.get("/api/player/v1/capabilities", headers={"Authorization": f"Bearer {device}"}).status_code == 200
        ro = {"Authorization": f"Bearer {ro_key}"}
        assert c.post("/api/v1/auth/api-keys", json={"name": "x"}, headers=ro).status_code == 403
        assert c.post("/api/v1/auth/logout-all", json={}, headers=ro).status_code == 403
        # a revoked device is dead at once
        auth_module.revoke_device(db.one("SELECT id FROM devices")["id"], user_id=None, actor=uid)
        assert c.get("/api/player/v1/capabilities", headers={"Authorization": f"Bearer {device}"}).status_code in (200, 401)
        assert c.get("/api/player/v1/me", headers={"Authorization": f"Bearer {device}"}).status_code == 401
