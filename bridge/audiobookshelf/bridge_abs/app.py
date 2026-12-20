"""The Audiobookshelf server API, the slice Music Assistant's stock provider uses, answered from bookdoe.

LAN only: the bridge speaks plain HTTP and trusts whoever holds a bridge credential (see README.md)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections import defaultdict, deque

import aiohttp
import socketio
from aiohttp import web

from . import mapping as M
from .bookdoe import P, Bookdoe, NotFound, Unavailable
from .config import Config
from .service import Account, Prober
from .store import Store

log = logging.getLogger("bridge")
PUBLIC = {"/login", "/logout", "/auth/refresh", "/ping", "/healthcheck", "/healthz", "/status"}
PUBLIC_PREFIXES = ("/socket.io", "/bridge/stream/", "/bridge/probe/", "/public/session/")


def jerr(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def J(obj, status: int = 200) -> web.Response:
    return web.json_response(obj, status=status)


def scrub(text: str) -> str:
    """Request lines must carry no credential: query tokens and the per-session stream keys are removed."""
    text = re.sub(r"(token=)[^&\s]+", r"\1<redacted>", text)
    return re.sub(r"(/bridge/(?:stream|probe)/|/public/session/)[^/\s?]+", r"\1<key>", text)


def unsafe_id(value: str) -> bool:
    """An id from the path that could step out of the bookdoe path it is put into (`..`, a slash, a backslash)."""
    return not value or ".." in value or any(c in value for c in "/\\\0")


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.store = Store(cfg.data_dir, cfg.session_ttl)
        self.prober = Prober(cfg, self.store)
        self.http: aiohttp.ClientSession | None = None
        self.accounts: dict[str, Account] = {}
        self.tokens: list[tuple[str, str]] = []  # (token, user name)
        self.passwords: dict[str, str] = {u.name.lower(): u.password for u in cfg.users if u.password}
        self.failures: dict[str, deque] = defaultdict(deque)
        for u in cfg.users:
            if u.password:
                self.tokens.append((self.login_token(u.name), u.name))
            if u.api_key:
                self.tokens.append((u.api_key, u.name))
        self.sio = socketio.AsyncServer(async_mode="aiohttp", cors_allowed_origins="*", logger=False, engineio_logger=False)

    # tokens are derived from the persisted signing key, so they are the same after a restart
    def login_token(self, name: str) -> str:
        return "brl_" + hmac.new(self.store.signing_key, f"login:{name.lower()}".encode(), hashlib.sha256).hexdigest()[:48]

    def account_for_token(self, token: str | None) -> Account | None:
        if not token:
            return None
        found = None
        for tok, name in self.tokens:  # compare against all: no early exit on the first match
            if hmac.compare_digest(token.encode(), tok.encode()):
                found = name
        return self.accounts.get(found) if found else None

    def account_by_name(self, name: str) -> Account | None:
        return next((a for a in self.accounts.values() if a.name.lower() == name.lower()), None)

    def login_blocked(self, ip: str) -> bool:
        q, now = self.failures[ip], time.time()
        while q and now - q[0] > 600:
            q.popleft()
        return len(q) >= self.cfg.login_max_failures

    async def start(self, _app) -> None:
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600, sock_connect=10))
        for u in self.cfg.users:
            self.accounts[u.name] = Account(u, Bookdoe(self.http, self.cfg.bookdoe_url, u.bookdoe_token, u.name, self.cfg.api_timeout),
                                            self.store, self.prober, self.cfg)
        log.info("bridge started for %d user(s): %s", len(self.accounts), ", ".join(self.accounts))

    async def stop(self, _app) -> None:
        for t in list(self.prober.tasks.values()):
            t.cancel()
        if self.http:
            await self.http.close()


def _token_of(request: web.Request) -> str | None:
    h = request.headers.get("Authorization", "")
    return h[7:] if h.startswith("Bearer ") else request.query.get("token")


@web.middleware
async def middleware(request: web.Request, handler):
    b: Bridge = request.app["bridge"]
    path = request.path
    if path.startswith("/socket.io"):
        return await handler(request)
    started = time.time()
    status = 500
    try:
        request["json"], request["json_list"] = {}, []
        if request.method in ("POST", "PATCH", "PUT") and request.can_read_body:
            try:
                body = await request.text()
                parsed = json.loads(body) if body else {}
                request["json"] = parsed if isinstance(parsed, dict) else {}
                request["json_list"] = [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
            except ValueError:
                status = 400
                return jerr(400, "invalid JSON body")
        if any(unsafe_id(v) for k, v in request.match_info.items() if k != "tail"):
            status = 404
            return jerr(404, "not found")
        request["account"] = None
        if not (path in PUBLIC or path.startswith(PUBLIC_PREFIXES)):
            request["account"] = b.account_for_token(_token_of(request))
            if request["account"] is None:
                status = 401
                return jerr(401, "Unauthorized")
        sep = request["account"].separation if request["account"] else None
        if sep and "item" in request.match_info:
            request.match_info["item"] = sep.inbound(request.match_info["item"])
        if sep and isinstance(request["json"].get("libraryItemIds"), list):
            request["json"]["libraryItemIds"] = [sep.inbound(i) for i in request["json"]["libraryItemIds"]
                                                 if isinstance(i, str) and i.startswith(sep.marker)]
        try:
            resp = await handler(request)
            if sep and resp.status == 200 and resp.content_type == "application/json":
                resp = J(sep.outbound(json.loads(resp.body)))
        except web.HTTPException as exc:
            if exc.status >= 400 and not (exc.content_type == "application/json"):
                resp = jerr(exc.status, exc.reason or "error")
            else:
                raise
        status = resp.status
        return resp
    except NotFound:
        status = 404
        return jerr(404, "not found")
    except Unavailable as exc:
        status = 502
        return jerr(502, str(exc))
    except web.HTTPException as exc:
        status = exc.status
        raise
    except Exception:
        log.exception("unhandled error on %s %s", request.method, scrub(path))
        status = 500
        return jerr(500, "internal error")
    finally:
        if status >= 400 or not path.startswith("/bridge/"):
            log.log(logging.INFO if status >= 400 else logging.DEBUG, "%s %s %s (%.0f ms)", request.method,
                    scrub(request.path_qs), status, (time.time() - started) * 1000)


# ------------------------------------------------------------------ auth routes
def _acct(request: web.Request) -> Account:
    return request["account"]


def _user_json(a: Account, progress: list[dict], token: str | None) -> dict:
    return M.login_response(M.user_obj(a.user_id, a.name, progress, token))


async def login(request: web.Request):
    b: Bridge = request.app["bridge"]
    ip = request.remote or "?"
    if b.login_blocked(ip):
        return jerr(429, "too many failed logins, try again later")
    body = request["json"]
    name, password = str(body.get("username", "")), str(body.get("password", ""))
    expected = b.passwords.get(name.lower())
    acct = b.account_by_name(name)
    ok = bool(expected and acct and hmac.compare_digest(password.encode(), expected.encode()))
    if not ok:
        b.failures[ip].append(time.time())
        log.warning("failed login for %r from %s", name[:40], ip)
        return web.Response(status=401, text="Invalid username or password")
    return J(_user_json(acct, [], b.login_token(acct.name)))


async def authorize(request: web.Request):
    return J(_user_json(_acct(request), [], None))


async def logout(_request: web.Request):
    return J({})


async def auth_refresh(request: web.Request):
    """Tokens here do not expire, so a refresh hands the same token back (aioaudiobookshelf >= 0.1.24 flow)."""
    b: Bridge = request.app["bridge"]
    tok = request.headers.get("x-refresh-token")
    acct = b.account_for_token(tok)
    if not acct:
        return jerr(401, "invalid refresh token")
    user = M.user_obj(acct.user_id, acct.name, [], None)
    user["accessToken"] = user["refreshToken"] = tok
    return J(M.login_response(user))


async def ping(_):
    return J({"success": True})


async def healthcheck(_):
    return web.Response(text="OK")


async def status(_):
    return J({"isInit": True, "language": "en-us", "app": "audiobookshelf", "serverVersion": M.SERVER_VERSION,
              "authMethods": ["local"]})


# ------------------------------------------------------------------ catalogue routes
async def libraries(_):
    return J({"libraries": M.libraries()})


async def library_one(request):
    lib = next((x for x in M.libraries() if x["id"] == request.match_info["lib"]), None)
    if not lib:
        raise NotFound("library")
    return J(lib)


def page_params(request) -> tuple[int, int]:
    def num(name: str, default: int) -> int:
        try:
            return max(0, int(request.query.get(name, default)))
        except ValueError:
            return default
    return num("limit", 10), num("page", 0)


async def library_items(request):
    limit, pg = page_params(request)
    res = await _acct(request).library_items(request.match_info["lib"], request.query.get("filter", ""))
    return J(M.page(limit, pg, res))


async def empty_pages(request):
    limit, pg = page_params(request)
    return J({"total": 0, "limit": limit, "page": pg, "results": []})


async def library_series(request):
    if request.match_info["lib"] != M.LIB_BOOKS:
        return await empty_pages(request)
    limit, pg = page_params(request)
    return J(M.page(limit, pg, await _acct(request).library_series()))


async def personalized(request):
    if request.match_info["lib"] != M.LIB_BOOKS:
        return J([])
    try:
        limit = int(request.query.get("limit", 10))
    except ValueError:
        limit = 10
    return J(await _acct(request).shelves(max(1, limit)))


async def narrators(request):
    if request.match_info["lib"] != M.LIB_BOOKS:
        return J({"narrators": []})
    return J({"narrators": await _acct(request).narrators()})


async def authors(request):
    if request.match_info["lib"] != M.LIB_BOOKS:
        return J({"authors": []})
    return J({"authors": [M.author_obj(a, a.get("book_count", 0)) for a in await _acct(request).authors()]})


async def author_one(request):
    inc = set(request.query.get("include", "").split(","))
    return J(await _acct(request).author_detail(request.match_info["author"], "items" in inc or "series" in inc, "series" in inc))


async def series_one(request):
    return J(await _acct(request).series_detail(request.match_info["series"], "progress" in request.query.get("include", "")))


async def library_collections(request):
    limit, pg = page_params(request)
    return J(M.page(limit, pg, await _acct(request).collections(request.match_info["lib"])))


async def collection_one(request):
    return J(await _acct(request).collection(request.match_info["collection"]))


async def search(request):
    q = request.query.get("q", "").strip()
    if not q:
        return jerr(400, "No query string")
    try:
        limit = max(1, int(request.query.get("limit", 12)))
    except ValueError:
        limit = 12
    return J(await _acct(request).search(request.match_info["lib"], q, limit))


async def items_batch(request):
    ids = [i for i in request["json"].get("libraryItemIds") or [] if isinstance(i, str)]
    return J({"libraryItems": await _acct(request).items_batch(ids)})


async def item_get(request):
    return J(await _acct(request).item(request.match_info["item"]))


async def cover(request):
    a, iid = _acct(request), request.match_info["item"]
    if iid.startswith("pod_"):
        await a.bd.get(f"{P}/podcasts/shows/{iid[4:]}", ttl=30)  # not on this user's shelf: bookdoe says 404
    else:
        await a.work_detail(M.split_book(iid)[0])
    path = f"/api/player/v1/podcasts/shows/{iid[4:]}/cover" if iid.startswith("pod_") \
        else f"/api/player/v1/library/{M.split_book(iid)[0]}/cover"
    return await a.bd.proxy(request, path)


# ------------------------------------------------------------------ progress routes
async def me(request):
    a = _acct(request)
    return J(M.user_obj(a.user_id, a.name, await a.all_progress()))


async def items_in_progress(request):
    return J({"libraryItems": await _acct(request).items_in_progress()})


async def progress_get(request):
    a, item, ep = _acct(request), request.match_info["item"], request.match_info.get("ep")
    p = await (a.episode_progress(item[4:], ep) if ep else a.book_progress(item))
    if p is None:
        raise NotFound("progress")
    return J(p)


async def progress_patch(request):
    await _acct(request).patch_progress(request.match_info["item"], request.match_info.get("ep"), request["json"])
    return J({})


async def progress_delete(request):
    await _acct(request).delete_progress(request.match_info["item"])
    return J({})


async def progress_all(request):
    return J({"mediaProgress": await _acct(request).all_progress()})


def _inbound(request, item_id) -> str | None:
    """An item id from a request body, mapped like a path id; None when it is missing or not this user's."""
    if not isinstance(item_id, str) or not item_id:
        return None
    sep = _acct(request).separation
    try:
        return sep.inbound(item_id) if sep else item_id
    except NotFound:
        return None


async def progress_batch(request):
    """Queued updates from a client that was offline, oldest first (see Account.batch_progress)."""
    if not request["json_list"]:
        return jerr(400, "Missing request payload")
    updates = [(i, b) for b in request["json_list"] if (i := _inbound(request, b.get("libraryItemId")))]
    await _acct(request).batch_progress(updates)
    return J({})


async def _local_sessions(request, sessions: list) -> list[dict]:
    """One answer per session, in the order sent; an id that is not this user's is refused like a missing item."""
    sessions = [s for s in sessions if isinstance(s, dict)]
    items = [_inbound(request, s.get("libraryItemId")) for s in sessions]
    synced = iter(await _acct(request).sync_local([(i, s) for i, s in zip(items, sessions, strict=True) if i]))
    return [next(synced) if i else {"id": s.get("id"), "success": False, "error": "Media item not found"}
            for i, s in zip(items, sessions, strict=True)]


async def session_local(request):
    res = (await _local_sessions(request, [request["json"]]))[0]
    return J({}) if res["success"] else jerr(404 if res["error"] == "Media item not found" else 502, res["error"])


async def session_local_all(request):
    sessions = request["json"].get("sessions")
    return J({"results": await _local_sessions(request, sessions if isinstance(sessions, list) else [])})


# ------------------------------------------------------------------ sessions
async def play(request):
    ep = request.match_info.get("ep")
    return J(await _acct(request).open_session(request.match_info["item"], ep, request["json"]))


def _session(request) -> tuple[str, dict]:
    sid = request.match_info["sid"]
    rec = request.app["bridge"].store.sessions.get(sid)
    if not rec or rec["user"] != _acct(request).name:
        raise NotFound("session")
    return sid, rec


async def session_get(request):
    sid, rec = _session(request)
    return J(await _acct(request).session_get(sid, rec))


async def session_sync(request):
    sid, rec = _session(request)
    await _acct(request).session_sync(sid, rec, request["json"])
    return J({})


async def session_close(request):
    sid, rec = _session(request)
    await _acct(request).session_close(sid, rec, request["json"])
    return J({})


# ------------------------------------------------------------------ media
async def stream(request):
    """Per-session stream: the unguessable key in the path is the credential (ffmpeg fetches these)."""
    b: Bridge = request.app["bridge"]
    hit = b.store.session_by_key(request.match_info["key"])
    if not hit:
        raise NotFound("stream")
    sid, rec = hit
    try:
        n = int(request.match_info["n"])
    except ValueError:
        raise NotFound("track") from None
    acct = b.accounts.get(rec["user"])
    if not acct:
        raise NotFound("stream")
    b.store.touch_session(sid)
    return await acct.bd.proxy(request, await acct.stream_path(rec, n))


async def media_book(request):
    a = _acct(request)
    try:
        n = int(request.match_info["n"])
    except ValueError:
        raise NotFound("track") from None
    return await a.bd.proxy(request, await a.book_file_path(request.match_info["item"], n))


async def item_file(request):
    """`/api/items/{item}/file/{ino}`: one audio file by the `ino` the item lists, Range kept (Plappa streams this
    way, with the Bearer header or `?token=`). `.../download` is the same bytes as an attachment (the official app's
    offline download, one request per file of a multipart book)."""
    a = _acct(request)
    path, name = await a.file_by_ino(request.match_info["item"], request.match_info["ino"])
    extra = {"Content-Disposition": f'attachment; filename="{name}"'} if request.path.endswith("/download") else None
    return await a.bd.proxy(request, path, extra)


async def public_track(request):
    """`/public/session/{sid}/track/{index}`: the stream URL the official app builds itself (ABS 2.22 and later),
    track index from 1. As in Audiobookshelf the open session's id is the credential (128 random bits); a session
    id from before that, 64 bits, also needs its owner's token."""
    b: Bridge = request.app["bridge"]
    sid = request.match_info["sid"]
    rec = b.store.sessions.get(sid)
    acct = b.accounts.get(rec["user"]) if rec else None
    if not acct or (len(sid) < 36 and b.account_for_token(_token_of(request)) is not acct):
        raise NotFound("session")
    try:
        n = int(request.match_info["index"]) - 1
    except ValueError:
        raise NotFound("track") from None
    b.store.touch_session(sid)
    return await acct.bd.proxy(request, await acct.stream_path(rec, n))


async def media_episode(request):
    a = _acct(request)
    return await a.bd.proxy(request, f"/api/player/v1/podcasts/episodes/{request.match_info['ep']}/audio")


async def probe_media(request):
    b: Bridge = request.app["bridge"]
    if request.remote not in ("127.0.0.1", "::1"):
        raise NotFound("probe")
    hit = b.prober.keys.get(request.match_info["key"])
    if not hit:
        raise NotFound("probe")
    bd, path = hit
    return await bd.proxy(request, path)


async def unknown(request):
    log.info("unknown endpoint %s %s", request.method, scrub(request.path))
    return jerr(404, "not found")


# ------------------------------------------------------------------ socket.io
def attach_socket(b: Bridge) -> None:
    sio = b.sio

    @sio.on("auth")
    async def on_auth(sid, token):
        if not (isinstance(token, str) and b.account_for_token(token)):
            log.info("socket auth refused")
            await sio.disconnect(sid)


ROUTES = [
    ("POST", "/login", login), ("POST", "/logout", logout), ("POST", "/auth/refresh", auth_refresh),
    ("GET", "/ping", ping), ("GET", "/healthcheck", healthcheck), ("GET", "/healthz", healthcheck), ("GET", "/status", status),
    ("POST", "/api/authorize", authorize),
    ("GET", "/api/libraries", libraries), ("GET", "/api/libraries/{lib}", library_one),
    ("GET", "/api/libraries/{lib}/items", library_items),
    ("GET", "/api/libraries/{lib}/narrators", narrators), ("GET", "/api/libraries/{lib}/authors", authors),
    ("GET", "/api/libraries/{lib}/series", library_series),
    ("GET", "/api/libraries/{lib}/collections", library_collections), ("GET", "/api/libraries/{lib}/playlists", empty_pages),
    ("GET", "/api/libraries/{lib}/search", search),
    ("GET", "/api/libraries/{lib}/personalized", personalized),
    ("GET", "/api/authors/{author}", author_one), ("GET", "/api/series/{series}", series_one),
    ("GET", "/api/collections/{collection}", collection_one),
    ("POST", "/api/items/batch/get", items_batch), ("GET", "/api/items/{item}", item_get),
    ("GET", "/api/items/{item}/cover", cover),
    ("POST", "/api/items/{item}/play", play), ("POST", "/api/items/{item}/play/{ep}", play),
    ("GET", "/api/me", me), ("GET", "/api/me/items-in-progress", items_in_progress),
    ("GET", "/api/me/progress", progress_all), ("PATCH", "/api/me/progress/batch/update", progress_batch),
    ("GET", "/api/me/progress/{item}", progress_get), ("GET", "/api/me/progress/{item}/{ep}", progress_get),
    ("PATCH", "/api/me/progress/{item}", progress_patch), ("PATCH", "/api/me/progress/{item}/{ep}", progress_patch),
    ("DELETE", "/api/me/progress/{item}", progress_delete),
    ("POST", "/api/session/local", session_local), ("POST", "/api/session/local-all", session_local_all),
    ("GET", "/api/session/{sid}", session_get),("POST", "/api/session/{sid}/sync", session_sync),
    ("POST", "/api/session/{sid}/close", session_close),
    ("GET", "/bridge/stream/{key}/{n}", stream), ("GET", "/bridge/probe/{key}", probe_media),
    ("GET", "/bridge/media/{item}/{n}", media_book), ("GET", "/bridge/media-ep/{ep}", media_episode),
    *[(m, path, h) for m in ("GET", "HEAD") for path, h in (
        ("/api/items/{item}/file/{ino}", item_file), ("/api/items/{item}/file/{ino}/download", item_file),
        ("/public/session/{sid}/track/{index}", public_track))],
]


def make_app(cfg: Config) -> web.Application:
    b = Bridge(cfg)
    app = web.Application(middlewares=[middleware])
    app["bridge"] = b
    b.sio.attach(app)
    attach_socket(b)
    for method, path, handler in ROUTES:
        app.router.add_route(method, path, handler)
        if path.startswith("/api/"):
            # aioaudiobookshelf joins url + "/" + "/api/...": a real server tolerates the double slash, so do we
            # (MA's provider has been seen calling "////api/me": every depth up to four works)
            for extra in range(1, 4):
                app.router.add_route(method, "/" * extra + path, handler)
    app.router.add_route("*", "/{tail:.*}", unknown)
    app.on_startup.append(b.start)
    app.on_cleanup.append(b.stop)
    return app
