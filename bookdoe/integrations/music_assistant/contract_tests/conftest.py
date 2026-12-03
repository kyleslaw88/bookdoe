"""Fixtures for the Music Assistant contract tests: a fake bookdoe (aiohttp) with the response shapes
of the real Player API, and a Music Assistant stand-in around the REAL 2.10.13 provider classes."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web

TOKEN = "device-" + "token-for-tests"  # not a real credential
API = "/api/player/v1"
PKG = Path(__file__).resolve().parents[1] / "bookdoe"
DATA = {"single": bytes(range(256)) * 4, "p1": b"1" * 300, "p2": b"2" * 300, "p3": b"3" * 300, "ep": b"E" * 500}

WORKS = {
    "w-single": {"id": "w-single", "title": "Single File Book", "authors": [{"name": "Ann Author"}],
                 "narrators": [{"name": "Ned Narrator"}], "cover_url": "/api/player/v1/library/w-single/cover",
                 "description": "One M4B", "assets": [{"id": "as-single", "kind": "audiobook", "format": "m4b",
                                                        "readable": True, "duration_seconds": 90}],
                 "files": [("f-single", 90.0, "single")],
                 "chapters": [{"title": "Opening", "start": 0}, {"title": "Middle", "start": 45}]},
    "w-multi": {"id": "w-multi", "title": "Multi File Book", "authors": [{"name": "Mo Author"}], "narrators": [],
                "cover_url": None, "description": None,
                "assets": [{"id": "as-multi", "kind": "audiobook", "format": "mp3", "readable": True, "duration_seconds": 90}],
                "files": [("f-p1", 30.0, "p1"), ("f-p2", 30.0, "p2"), ("f-p3", 30.0, "p3")], "chapters": []},
    "w-nodur": {"id": "w-nodur", "title": "No Durations", "authors": [], "narrators": [], "cover_url": None,
                "description": None,
                "assets": [{"id": "as-nodur", "kind": "audiobook", "format": "mp3", "readable": True, "duration_seconds": None}],
                "files": [("f-n1", None, "p1"), ("f-n2", None, "p2")], "chapters": []},
}


class FakeBookdoe:
    """Enough of /api/player/v1 for the provider; records requests and the progress it was sent."""

    def __init__(self):
        self.requests: list[tuple[str, str, str | None]] = []  # method, path, Range
        self.progress: dict[str, dict] = {}
        self.episode_progress: dict[str, float] = {}
        self.url = ""

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._auth])
        r = app.router
        r.add_get(f"{API}/me", self._me)
        r.add_get(f"{API}/library", self._library)
        r.add_get(f"{API}/library/{{work}}", self._work)
        r.add_get(f"{API}/library/{{work}}/cover", self._cover)
        r.add_get(f"{API}/audio/{{work}}/{{asset}}", self._audio)
        r.add_put(f"{API}/progress/{{asset}}", self._put_progress)
        r.add_get(f"{API}/podcasts", self._podcasts)
        r.add_get(f"{API}/podcasts/shows/{{show}}", self._show)
        r.add_get(f"{API}/podcasts/episodes/{{ep}}", self._episode)
        r.add_get(f"{API}/podcasts/episodes/{{ep}}/audio", self._episode_audio)
        r.add_post(f"{API}/podcasts/episodes/{{ep}}/progress", self._episode_progress)
        r.add_get("/api/v1/library/{work}/files/{file}", self._file)
        return app

    @web.middleware
    async def _auth(self, request, handler):
        self.requests.append((request.method, request.path, request.headers.get("Range")))
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.json_response({"error": "unauthorized"}, status=401)
        return await handler(request)

    async def _me(self, _):
        return web.json_response({"id": "u1", "account_type": "adult"})

    async def _library(self, request):
        items = [{k: v for k, v in w.items() if k not in ("files", "chapters")} for w in WORKS.values()]
        q = request.query.get("q")
        if q:
            items = [w for w in items if q.lower() in w["title"].lower()]
        off, lim = int(request.query.get("offset", 0)), int(request.query.get("limit", 50))
        return web.json_response({"items": items[off:off + lim], "total": len(items)})

    async def _work(self, request):
        w = WORKS.get(request.match_info["work"])
        if not w:
            raise web.HTTPNotFound
        return web.json_response({k: v for k, v in w.items() if k not in ("files", "chapters")})

    async def _cover(self, _):
        return web.Response(body=b"\x89PNGcover", content_type="image/png")

    async def _audio(self, request):
        w = WORKS.get(request.match_info["work"])
        if not w:
            raise web.HTTPNotFound
        a = w["assets"][0]
        files = [{"id": fid, "duration_seconds": dur, "url": f"/api/v1/library/{w['id']}/files/{fid}"}
                 for fid, dur, _ in w["files"]]
        total = sum(f["duration_seconds"] or 0 for f in files) or None
        return web.json_response({"work_id": w["id"], "title": w["title"], "asset_id": a["id"], "format": a["format"],
                                  "files": files, "chapters": w["chapters"], "duration_seconds": total,
                                  "progress": self.progress.get(a["id"])})

    async def _put_progress(self, request):
        body = await request.json()
        self.progress[request.match_info["asset"]] = {**body, "updated_at": time.time()}
        return web.json_response({"applied": True})

    async def _file(self, request):
        for w in WORKS.values():
            for fid, _, key in w["files"]:
                if fid == request.match_info["file"]:
                    return self._ranged(request, DATA[key])
        raise web.HTTPNotFound

    @staticmethod
    def _ranged(request, data: bytes) -> web.Response:
        if rng := request.headers.get("Range"):
            start = int(rng.split("=")[1].split("-")[0])
            return web.Response(status=206, body=data[start:], headers={
                "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}", "Accept-Ranges": "bytes"})
        return web.Response(body=data, headers={"Accept-Ranges": "bytes"})

    async def _podcasts(self, _):
        return web.json_response({"shows": [{"id": "s1", "title": "Fake Show", "cover_url": None}]})

    async def _show(self, request):
        if request.match_info["show"] != "s1":
            raise web.HTTPNotFound
        eps = [{"id": "e1", "title": "Episode One", "duration_seconds": 60.0, "missing": False},
               {"id": "e2", "title": "Gone", "duration_seconds": 60.0, "missing": True}]
        return web.json_response({"id": "s1", "title": "Fake Show", "seasons": [{"episodes": eps}]})

    async def _episode(self, request):
        if request.match_info["ep"] != "e1":
            raise web.HTTPNotFound
        return web.json_response({"episode_id": "e1", "show_id": "s1", "title": "Episode One", "duration_seconds": 60.0,
                                  "url": f"{API}/podcasts/episodes/e1/audio",
                                  "position_seconds": self.episode_progress.get("e1", 0.0)})

    async def _episode_audio(self, request):
        return self._ranged(request, DATA["ep"])

    async def _episode_progress(self, request):
        body = await request.json()
        self.episode_progress[request.match_info["ep"]] = body["position_seconds"]
        return web.json_response({"ok": True})


@pytest_asyncio.fixture
async def bookdoe():
    fake = FakeBookdoe()
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    yield fake
    await runner.cleanup()


@pytest_asyncio.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


class FakeStreams:
    base_url = "http://ma.test:8097"

    def __init__(self):
        self.routes: dict[str, object] = {}

    def register_dynamic_route(self, path, handler, *args, **kwargs):
        self.routes[path] = handler
        return lambda: self.routes.pop(path, None)


def make_mass(session, *, version="2.10.13", token=TOKEN, url="", options=None):
    """The parts of MusicAssistant the provider touches; everything else is the real package."""
    setup_data = {"url": url, "token": token}
    values = dict(options or {})
    config = SimpleNamespace(
        get=lambda key, default=None: setup_data if key.endswith("/setup_data") else default,
        decrypt_string=lambda s: s,
        get_raw_provider_config_value=lambda instance, key: values.get(key),
    )
    return SimpleNamespace(version=version, http_session=session, streams=FakeStreams(), config=config,
                           cache=SimpleNamespace(), loop=None, logger=None)


@pytest.fixture
def manifest():
    from music_assistant_models.provider import ProviderManifest
    return asyncio.run(ProviderManifest.parse(str(PKG / "manifest.json")))


@pytest_asyncio.fixture
async def aiohttp_client_like(session):
    """GET a URL from the stream server stand-in: Music Assistant's real stream server would serve the
    dynamic route the provider registered; here the same handler runs in a real aiohttp server."""
    runners = []

    async def get(mass, url: str, byte_range: str | None = None) -> tuple[bytes, int]:
        from urllib.parse import urlsplit
        parts = urlsplit(url)
        app = web.Application()
        for path, handler in mass.streams.routes.items():
            app.router.add_get(path, handler)
        runner = web.AppRunner(app)
        await runner.setup()
        runners.append(runner)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        headers = {"Range": byte_range} if byte_range else {}
        async with session.get(f"http://127.0.0.1:{port}{parts.path}?{parts.query}", headers=headers) as r:
            return await r.read(), r.status

    yield get
    for runner in runners:
        await runner.cleanup()
