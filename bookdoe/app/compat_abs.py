"""Audiobookshelf-compatible API, foundation (issue #211; endpoint set from the spike, docs/COMPAT_PLAYERS.md).

Third-party players that speak the Audiobookshelf (ABS) server API (Plappa, the official ABS app, ShelfPlayer) sign in
here. The routes live under ``PREFIX`` and only match while the flag is on: off, a request falls through to the rest of
the app exactly as if the routes were never mounted. Library, streaming and progress routes are later issues
(#212-#214); this module only ever exposes sign-in and identity, never an admin or a write endpoint.

Credentials: a sign-in (``POST /login``) with a local password, or with an API key typed as the password (the "app
password" of an OIDC account), mints an access token (``alxabs_``) and a refresh token (``alxabsr_``). Only their
SHA-256 is stored (``compat_tokens``, migration step 56). They are accepted here and nowhere else, and a bookdoe API
key sent as Bearer works here too. docs/SECURITY.md has the threat model.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from starlette.routing import Match

from . import auth, db

PREFIX = "/compat/abs"
SETTING_KEY = "compat.abs_enabled"
ENV_NAME = "BOOKDOE_COMPAT_ABS"   # the issue's pre-rename name is read as this one (legacy.py)
API = "abs"
# The ABS release whose client contract this subset follows: from 2.26.0 clients refresh through /auth/refresh with
# x-refresh-token (spike 2.2 row 4). A fixed string, so /status does not reveal bookdoe's own version.
SERVER_VERSION = "2.26.0"
ACCESS_PREFIX = "alxabs_"
REFRESH_PREFIX = "alxabsr_"
ACCESS_TTL = 3600.0               # ABS's own access-token lifetime
REFRESH_TTL = 30 * 86400.0        # sliding: every refresh starts a new 30 days
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_SCOPE_FLAG = "alx_compat_abs"

# --- Rate limits (in memory, per process, like auth's login throttle) -----------------------------------------------
# Sign-in failures use auth's throttle (5 per IP or user name, then 60 s). Unknown bearer or refresh tokens count per
# client address; one sign-in may make at most TOKEN_RATE requests per TOKEN_WINDOW.
_clock = time.monotonic
BAD_TOKEN_LIMIT = 20
BAD_TOKEN_WINDOW = 300.0
BAD_TOKEN_LOCKOUT = 300.0
TOKEN_RATE = 600
TOKEN_WINDOW = 60.0
_MAX_KEYS = 10000
_bad_tokens: dict[str, list[float]] = {}    # ip -> [failures, window_start, locked_until]
_token_use: dict[str, list[float]] = {}     # sign-in id or api key id -> [window_start, requests]


def abs_enabled() -> bool:
    """True when the ABS compat API is on: the env var wins when set to a recognised value, else the stored setting."""
    raw = (os.getenv(ENV_NAME) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return bool(db.get_setting(SETTING_KEY, False))


def env_override() -> bool | None:
    """The env var's verdict when it decides the flag (the Settings toggle is then read-only), else None."""
    raw = (os.getenv(ENV_NAME) or "").strip().lower()
    return True if raw in _TRUE else False if raw in _FALSE else None


class _GatedRoute(APIRoute):
    """A route that does not match while the flag is off, so the request goes on to the next route (the SPA fallback
    answers 404 for /compat/) just as if this router had never been included. Only paths under PREFIX read the flag,
    once per request."""

    def matches(self, scope):
        path = scope.get("path", "")
        if scope.get("type") != "http" or not (path == PREFIX or path.startswith(PREFIX + "/")):
            return Match.NONE, {}
        if _SCOPE_FLAG not in scope:
            scope[_SCOPE_FLAG] = abs_enabled()
        if not scope[_SCOPE_FLAG]:
            return Match.NONE, {}
        return super().matches(scope)


router = APIRouter(prefix=PREFIX, route_class=_GatedRoute, include_in_schema=False)
# Token management for the signed-in person (Management > Settings > Player apps); an ordinary always-mounted route.
manage_router = APIRouter(prefix="/api/v1/compat/abs", tags=["compat"])


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _unauthorized() -> HTTPException:
    # The same answer for a missing, unknown, expired or revoked token: nothing about the library or the account.
    return HTTPException(401, "Unauthorized")


def _prune(table: dict[str, list[float]], stale) -> None:
    if len(table) > _MAX_KEYS:
        for k in [k for k, v in table.items() if stale(v)]:
            del table[k]


def _check_bad_tokens(request: Request) -> None:
    entry = _bad_tokens.get(auth.client_ip(request))
    now = _clock()
    if entry and entry[2] > now:
        raise HTTPException(429, "Too many requests", headers={"Retry-After": str(int(entry[2] - now) + 1)})


def _record_bad_token(request: Request) -> None:
    now = _clock()
    _prune(_bad_tokens, lambda v: v[2] <= now and now - v[1] > BAD_TOKEN_WINDOW)
    entry = _bad_tokens.setdefault(auth.client_ip(request), [0, now, 0.0])
    if now - entry[1] > BAD_TOKEN_WINDOW:
        entry[0], entry[1] = 0, now
    entry[0] += 1
    if entry[0] >= BAD_TOKEN_LIMIT:
        entry[0], entry[1], entry[2] = 0, now, now + BAD_TOKEN_LOCKOUT


def _count_use(key: str) -> None:
    now = _clock()
    _prune(_token_use, lambda v: now - v[0] > TOKEN_WINDOW)
    entry = _token_use.setdefault(key, [now, 0])
    if now - entry[0] > TOKEN_WINDOW:
        entry[0], entry[1] = now, 0
    entry[1] += 1
    if entry[1] > TOKEN_RATE:
        raise HTTPException(429, "Too many requests", headers={"Retry-After": str(int(entry[0] + TOKEN_WINDOW - now) + 1)})


# --- Sign-ins ---------------------------------------------------------------------------------------------------------
_LIVE_SQL = """SELECT u.*, c.id compat_id, c.session_version compat_sv, c.last_used_at compat_used FROM compat_tokens c
               JOIN users u ON u.id=c.user_id
               LEFT JOIN api_keys k ON k.id=c.api_key_id
               WHERE c.{col}=? AND c.api=? AND c.revoked_at IS NULL AND c.{exp}>?
                 AND (c.api_key_id IS NULL OR (k.revoked_at IS NULL AND (k.expires_at IS NULL OR k.expires_at>?)))"""


def _live_row(col: str, exp: str, token: str) -> dict[str, Any] | None:
    """The account behind a live sign-in, or None. A password change or demotion (session_version bump), a pending
    account, a deactivated account and a revoked or expired API key behind the sign-in all end it."""
    t = db.now()
    row = db.one(_LIVE_SQL.format(col=col, exp=exp), (_hash(token), API, t, t))
    if not row or int(row["compat_sv"]) != int(row.get("session_version") or 1) or auth.is_pending(row) or auth.is_disabled(row):
        return None
    return row


def _issue(user: dict[str, Any], *, method: str, client: str, api_key_id: str | None) -> tuple[str, str]:
    access, refresh = ACCESS_PREFIX + secrets.token_urlsafe(32), REFRESH_PREFIX + secrets.token_urlsafe(32)
    cid, t = db.uid(), db.now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO compat_tokens(id,user_id,api,client,login_method,api_key_id,access_hash,refresh_hash,"
            "access_expires_at,refresh_expires_at,session_version,created_at,last_used_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, user["id"], API, client, method, api_key_id, _hash(access), _hash(refresh), t + ACCESS_TTL,
             t + REFRESH_TTL, int(user.get("session_version") or 1), t, t),
        )
    db.add_history("compat.signin", f"'{user['username']}' signed in to the Audiobookshelf compat API ({client})",
                   data={"compat_id": cid, "user_id": user["id"], "method": method})
    return access, refresh


def revoke(compat_id: str, *, user_id: str | None) -> bool:
    """Revoke one sign-in; user_id limits it to that owner, None lets an administrator revoke anyone's."""
    sql, params = "UPDATE compat_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", [db.now(), compat_id]
    if user_id:
        sql, params = sql + " AND user_id=?", params + [user_id]
    with db.tx() as conn:
        cur = conn.execute(sql, tuple(params))
    if cur.rowcount:
        db.add_history("compat.revoked", "Audiobookshelf compat sign-in revoked", data={"compat_id": compat_id})
    return bool(cur.rowcount)


def list_signins(user_id: str | None) -> list[dict[str, Any]]:
    """Live sign-ins (metadata only; no token is retrievable). user_id=None lists every account's."""
    return db.all(
        """SELECT c.id,c.api,c.client,c.login_method,c.created_at,c.last_used_at,c.refresh_expires_at expires_at,
                  u.username owner FROM compat_tokens c JOIN users u ON u.id=c.user_id
           WHERE (?1 IS NULL OR c.user_id=?1) AND c.revoked_at IS NULL AND c.refresh_expires_at>?2
           ORDER BY c.created_at DESC""",
        (user_id, db.now()),
    )


def _touch(row: dict[str, Any]) -> None:
    t = db.now()
    if not row.get("compat_used") or t - row["compat_used"] > 60:
        with db.tx() as conn:
            conn.execute("UPDATE compat_tokens SET last_used_at=? WHERE id=?", (t, row["compat_id"]))


def _bearer(request: Request) -> str:
    authz = request.headers.get("authorization", "")
    return authz.split(" ", 1)[1].strip() if authz.lower().startswith("bearer ") else ""


def require_compat_user(request: Request) -> dict[str, Any]:
    """The account behind the Bearer token: a compat access token or a bookdoe API key. Nothing else is accepted
    here (no session cookie, no device token), and compat tokens are accepted nowhere else."""
    _check_bad_tokens(request)
    token = _bearer(request)
    row = None
    if token.startswith(ACCESS_PREFIX):
        row = _live_row("access_hash", "access_expires_at", token)
        if row:
            _touch(row)
            row["_auth_method"], key = "compat", row["compat_id"]
    elif token.startswith(auth.API_KEY_PREFIX):
        row = auth.user_for_api_key(token)
        if row and auth.is_pending(row):
            row = None
        if row:
            key = row["key_id"]
    if not row:
        _record_bad_token(request)
        raise _unauthorized()
    _count_use(key)
    row["_compat_token"] = token
    return row


# --- ABS payloads -----------------------------------------------------------------------------------------------------
def _ms(t: float | None) -> int | None:
    return int(t * 1000) if t else None


def user_json(user: dict[str, Any], access: str, refresh: str | None = None) -> dict[str, Any]:
    """The ABS user object (Auth.getUserLoginResponsePayload / User.toOldJSONForBrowser) with the fields the spike's
    clients read. Always type 'user' and no write permission, an administrator included: no admin or write route
    exists here, and a client must not offer one. Progress arrives with #214."""
    out = {
        "id": user["id"], "username": user["username"], "email": user.get("email"), "type": "user",
        "token": access, "accessToken": access,
        "mediaProgress": [], "seriesHideFromContinueListening": [], "bookmarks": [],
        "isActive": True, "isLocked": False, "lastSeen": _ms(user.get("last_login_at")), "createdAt": _ms(user.get("created_at")),
        "permissions": {"download": True, "update": False, "delete": False, "upload": False, "createEreader": False,
                        "accessAllLibraries": True, "accessAllTags": True, "accessExplicitContent": True},
        "librariesAccessible": [], "itemTagsSelected": [], "hasOpenIDLink": False,
    }
    if refresh:
        out["refreshToken"] = refresh
    return out


def login_payload(user: dict[str, Any], access: str, refresh: str | None = None) -> dict[str, Any]:
    return {
        "user": user_json(user, access, refresh),
        "userDefaultLibraryId": None,   # libraries arrive with #212
        "serverSettings": {"id": "server-settings", "version": SERVER_VERSION, "language": "en-us"},
        "ereaderDevices": [],
        "Source": "bookdoe",
    }


# --- Routes -----------------------------------------------------------------------------------------------------------
class LoginBody(BaseModel):
    model_config = ConfigDict(extra="ignore")   # clients may add fields of their own; only these two are read
    username: str
    password: str


@router.get("/ping")
def ping():
    return {"success": True}


@router.get("/status")
def status():
    """The connect probe (spike 2.2 row 1). Says nothing about the library or bookdoe's version."""
    return {"app": "audiobookshelf", "serverVersion": SERVER_VERSION, "isInit": True, "language": "en-us",
            "authMethods": ["local"], "authFormData": {"authLoginCustomMessage": None}}


def _login_user(request: Request, username: str, password: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """Local password, or an API key of that very account typed as the password (an OIDC account's app password)."""
    if password.startswith(auth.API_KEY_PREFIX):
        row = auth.user_for_api_key(password)
        if row and row["username"].lower() == username.strip().lower():
            return row, "api_key", row["key_id"]
        return None, "api_key", None
    return auth.login_local(username, password), "password", None


@router.post("/login")
def login(body: LoginBody, request: Request):
    auth.throttle_check(request, body.username)
    user, method, key_id = _login_user(request, body.username, body.password)
    if not user:
        auth.throttle_failure(request, body.username)
        raise _unauthorized()
    auth.throttle_success(request, body.username)
    if auth.is_pending(user):
        raise HTTPException(403, auth.PENDING_DETAIL)
    access, refresh = _issue(user, method=method, client=auth.ua_summary(request.headers.get("user-agent")), api_key_id=key_id)
    return login_payload(user, access, refresh)


@router.post("/auth/refresh")
def refresh(request: Request):
    """Rotate both tokens of a sign-in (spike 2.2 row 4, plappa#491: the refresh token comes in x-refresh-token)."""
    _check_bad_tokens(request)
    presented = (request.headers.get("x-refresh-token") or "").strip()
    row = _live_row("refresh_hash", "refresh_expires_at", presented) if presented.startswith(REFRESH_PREFIX) else None
    if not row:
        _record_bad_token(request)
        raise _unauthorized()
    _count_use(row["compat_id"])
    access, new_refresh = ACCESS_PREFIX + secrets.token_urlsafe(32), REFRESH_PREFIX + secrets.token_urlsafe(32)
    t = db.now()
    with db.tx() as conn:
        # Guarded on the old hash: of two concurrent refreshes with one token only the first rotates.
        cur = conn.execute(
            "UPDATE compat_tokens SET access_hash=?,refresh_hash=?,access_expires_at=?,refresh_expires_at=?,last_used_at=? "
            "WHERE id=? AND refresh_hash=? AND revoked_at IS NULL",
            (_hash(access), _hash(new_refresh), t + ACCESS_TTL, t + REFRESH_TTL, t, row["compat_id"], _hash(presented)),
        )
    if not cur.rowcount:
        raise _unauthorized()
    return login_payload(row, access, new_refresh)


@router.post("/logout")
def logout(request: Request):
    """End the sign-in named by x-refresh-token or by its Bearer access token. Unknown tokens get the same 200."""
    presented = (request.headers.get("x-refresh-token") or "").strip()
    if presented.startswith(REFRESH_PREFIX):
        row = db.one("SELECT id FROM compat_tokens WHERE refresh_hash=? AND api=?", (_hash(presented), API))
    else:
        token = _bearer(request)
        row = db.one("SELECT id FROM compat_tokens WHERE access_hash=? AND api=?", (_hash(token), API)) if token.startswith(ACCESS_PREFIX) else None
    if row:
        revoke(row["id"], user_id=None)
    return {}


@router.post("/api/authorize")
def authorize(user=Depends(require_compat_user)):
    """A saved session's start-up check (spike 2.2 row 3, ShelfPlayer #456): who the token belongs to."""
    return login_payload(user, user["_compat_token"])


@manage_router.get("/tokens")
def my_signins(all: bool = False, user=Depends(auth.require_session_user)):
    """Live player-app sign-ins: the caller's own, or with all=true (administrators) everyone's."""
    if all and not user.get("is_admin"):
        raise HTTPException(403, "Administrator access required")
    return {"items": list_signins(None if all else user["id"])}


@manage_router.delete("/tokens/{compat_id}")
def revoke_signin(compat_id: str, request: Request, _=Depends(auth.require_csrf), user=Depends(auth.require_session_user)):
    if not revoke(compat_id, user_id=None if user.get("is_admin") else user["id"]):
        raise HTTPException(404, "Sign-in not found or already revoked")
    return {"ok": True}
