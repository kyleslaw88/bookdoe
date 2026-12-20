"""A fake bookdoe: the slice of /api/player/v1 the bridge uses, shaped like the real server (see
docs/PLAYER_API.md and the shapes recorded in the #736 validation). Two accounts with their own
progress, device-token auth only (like bookdoe: `?token=` is refused), Range-capable media, and a
log of every request so tests can assert what was written and which credential was sent."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from aiohttp import web

P = "/api/player/v1"
TOKENS = {"alxd_alice_token": "alice", "alxd_bob_token": "bob"}


def audio_bytes(n: int, tag: int) -> bytes:
    return bytes((tag + i) % 251 for i in range(n))


def build_catalogue() -> dict:
    def work(wid, title, authors, assets, **kw):
        return {"id": wid, "title": title, "subtitle": None, "sort_title": title, "authors": authors, "narrators": [],
                "series": [], "year": "2001", "language": "en", "has_cover": True, "cover_url": f"{P}/library/{wid}/cover",
                "formats": ["m4b"], "assets": assets, "rating": None, "read_status": None, "updated_at": 1700000000.0, **kw}

    def asset(aid, n, dur=None, fmt="m4b"):
        return {"id": aid, "kind": "audiobook", "format": fmt, "readable": True, "duration_seconds": dur,
                "formats": [fmt], "primary_format": fmt, "file_count": n, "size_bytes": 1000 * n}

    ann, bob = {"id": "au-ann", "name": "Ann Author"}, {"id": "au-bob", "name": "Bob Writer"}
    nar = [{"id": "na-nia", "name": "Nia Narrator"}]
    s1 = lambda pos: [{"id": "se-one", "name": "The Series", "position": pos}]  # noqa: E731
    works = [
        work("w-single", "Single File", [ann], [asset("a-single", 1, 90.0)], narrators=nar, series=s1("1")),
        work("w-multi", "Three Parts", [ann], [asset("a-multi", 3, 90.0, "mp3")], series=s1("2")),
        # an uncertain series: one book whose only series evidence is uncertain (bookdoe hides it by default)
        work("w-nodur", "No Durations", [bob], [asset("a-nodur", 2, None, "mp3")],
             series=[{"id": "se-maybe", "name": "Maybe A Saga", "position": None}]),
        work("w-done", "Finished Book", [bob], [asset("a-done", 1, 60.0)], read_status="finished"),
        work("w-ebook", "Only An Ebook", [bob], [{"id": "a-eb", "kind": "ebook", "format": "epub", "readable": True,
                                                  "duration_seconds": None, "file_count": 1, "size_bytes": 5}]),
        work("w-hidden", "Hidden From Bob", [ann], [asset("a-hidden", 1, 30.0)]),
    ]
    manifests = {
        ("w-single", "a-single"): ("m4b", [("f-single", 90.0, 9000)], [{"index": 0, "title": "One", "start": 0.0, "end": 45.0},
                                                                     {"index": 1, "title": "Two", "start": 45.0, "end": 90.0}]),
        ("w-multi", "a-multi"): ("mp3", [("f-p1", 30.0, 3000), ("f-p2", 30.0, 3000), ("f-p3", 30.0, 3000)], []),
        ("w-nodur", "a-nodur"): ("mp3", [("f-n1", None, 20000), ("f-n2", None, 30000)], []),
        ("w-done", "a-done"): ("m4b", [("f-done", 60.0, 6000)], []),
        ("w-hidden", "a-hidden"): ("m4b", [("f-hidden", 30.0, 3000)], []),
    }
    show = {"id": "sh-1", "title": "The Show", "cover_url": f"{P}/podcasts/shows/sh-1/cover", "seasons": [
        {"id": "se-1", "number": 1, "is_extras": False, "episodes": [
            {"id": "ep-1", "title": "Episode One", "release_date": "2024-01-02", "duration_seconds": 60.0, "description": "d",
             "missing": False, "played": False, "position_seconds": 0},
            {"id": "ep-2", "title": "Episode Two", "release_date": "2024-01-09", "duration_seconds": 60.0, "description": "",
             "missing": False, "played": False, "position_seconds": 0},
            {"id": "ep-gone", "title": "Gone", "release_date": "2024-01-16", "duration_seconds": 60.0, "description": "",
             "missing": True, "played": False, "position_seconds": 0}]}]}
    return {"works": works, "manifests": manifests, "show": show, "uncertain_series": {"se-maybe"},
            "favorites": {"alice": ["w-multi", "w-ebook", "w-single"], "bob": []}}


class FakeBookdoe:
    def __init__(self) -> None:
        self.cat = build_catalogue()
        self.progress: dict[str, dict[str, dict]] = {"alice": {}, "bob": {}}
        self.episodes: dict[str, dict[str, dict]] = {"alice": {}, "bob": {}}
        self.requests: list[dict] = []
        self.broken_works: set[str] = set()   # /library/{work} answers 500
        self.down = False
        self.hang = False
        self.hits: dict[str, int] = {}
        self.on_disk = {}

    # ---- plumbing
    def user_of(self, request: web.Request) -> str | None:
        h = request.headers.get("Authorization", "")
        return TOKENS.get(h[7:]) if h.startswith("Bearer ") else None

    def works_for(self, user: str) -> list[dict]:
        return [w for w in self.cat["works"] if not (user == "bob" and w["id"] == "w-hidden")]

    def view_work(self, user: str, w: dict) -> dict:
        w = dict(w)
        row = self.progress[user].get(w["assets"][0]["id"])
        if w["id"] != "w-done":
            w["read_status"] = "finished" if row and row.get("percent", 0) >= 0.999 else w["read_status"]
        return w

    def app(self) -> web.Application:
        @web.middleware
        async def mw(request, handler):
            self.requests.append({"m": request.method, "path": request.path, "qs": request.query_string,
                                  "auth": request.headers.get("Authorization"), "range": request.headers.get("Range"),
                                  "body": await request.text() if request.can_read_body else None})
            while self.hang:  # accept the request, never answer (tests clear the flag before they finish)
                await asyncio.sleep(0.05)
            if self.down:
                return web.Response(status=503)
            if "token" in request.query or self.user_of(request) is None:
                return web.json_response({"error": "unauthorized"}, status=401)
            request["user"] = self.user_of(request)
            return await handler(request)

        app = web.Application(middlewares=[mw])
        r = app.router
        r.add_get(f"{P}/library", self.library)
        r.add_get(f"{P}/library/{{work}}", self.library_work)
        r.add_get(f"{P}/library/{{work}}/cover", self.cover)
        r.add_get(f"{P}/audio/{{work}}/{{asset}}", self.audio)
        r.add_get("/api/v1/library/{work}/files/{file}", self.file)
        r.add_get(f"{P}/authors", self.authors)
        r.add_get(f"{P}/series", self.series)
        r.add_get(f"{P}/favorites", self.favorites)
        r.add_get(f"{P}/continue", self.cont)
        r.add_get(f"{P}/progress", self.progress_all)
        r.add_get(f"{P}/progress/{{asset}}", self.progress_one)
        r.add_put(f"{P}/progress/{{asset}}", self.progress_put)
        r.add_delete(f"{P}/progress/{{asset}}", self.progress_delete)
        r.add_get(f"{P}/podcasts", self.podcasts)
        r.add_get(f"{P}/podcasts/shows/{{show}}", self.show)
        r.add_get(f"{P}/podcasts/shows/{{show}}/cover", self.cover)
        r.add_get(f"{P}/podcasts/shows/{{show}}/next", self.show_next)
        r.add_get(f"{P}/podcasts/episodes/{{ep}}/audio", self.ep_audio)
        r.add_post(f"{P}/podcasts/episodes/{{ep}}/progress", self.ep_progress)
        r.add_post(f"{P}/podcasts/episodes/{{ep}}/played", self.ep_played)
        r.add_post(f"{P}/podcasts/episodes/{{ep}}/unplayed", self.ep_unplayed)
        return app

    # ---- catalogue
    async def library(self, request):
        q, user = request.query, request["user"]
        works = [self.view_work(user, w) for w in self.works_for(user)]
        if q.get("kind") == "audiobook":
            works = [w for w in works if any(a["kind"] == "audiobook" for a in w["assets"])]
        if q.get("author_id"):
            works = [w for w in works if any(a["id"] == q["author_id"] for a in w["authors"])]
        if q.get("series_id"):
            works = [w for w in works if any(s["id"] == q["series_id"] for s in w["series"])]
        lim, off = int(q.get("limit", 50)), int(q.get("offset", 0))
        return web.json_response({"items": works[off:off + lim], "total": len(works), "limit": lim, "offset": off,
                                  "server_time": 1.0})

    async def library_work(self, request):
        wid, user = request.match_info["work"], request["user"]
        if wid in self.broken_works:
            return web.Response(status=500)
        w = next((x for x in self.works_for(user) if x["id"] == wid), None)
        if not w:
            return web.json_response({"error": "nf"}, status=404)
        return web.json_response({**self.view_work(user, w), "description": "A book.", "favorite": False, "progress": []})

    async def cover(self, request):
        return web.Response(body=b"\xff\xd8JPEGDATA", content_type="image/jpeg")

    async def audio(self, request):
        key = (request.match_info["work"], request.match_info["asset"])
        self.hits["audio"] = self.hits.get("audio", 0) + 1
        if key not in self.cat["manifests"] or not any(w["id"] == key[0] for w in self.works_for(request["user"])):
            return web.json_response({"error": "nf"}, status=404)
        fmt, files, chapters = self.cat["manifests"][key]
        return web.json_response({
            "work_id": key[0], "asset_id": key[1], "kind": "audiobook", "format": fmt, "chapters": chapters,
            "files": [{"id": fid, "title": fid, "part_number": i + 1, "size_bytes": size, "duration_seconds": dur,
                       "url": f"/api/v1/library/{key[0]}/files/{fid}"} for i, (fid, dur, size) in enumerate(files)],
            "progress": None, "cover_url": None, "authors": "", "duration_seconds": None, "download_eligible": True})

    blobs: dict[str, bytes] = {}  # file id -> exact bytes to serve instead of the generated audio

    def _media(self, request, size: int, tag: int, fid: str | None = None):
        data = self.blobs.get(fid) or audio_bytes(size, tag)
        size = len(data)
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start, end = int(a or 0), int(b) if b else size - 1
            return web.Response(status=206, body=data[start:end + 1], content_type="audio/mpeg",
                                headers={"Content-Range": f"bytes {start}-{end}/{size}", "Accept-Ranges": "bytes"})
        return web.Response(body=data, content_type="audio/mpeg", headers={"Accept-Ranges": "bytes"})

    on_disk: dict[str, Path] = {}  # file id -> a real file, served like bookdoe's route (FileResponse, its type)
    MIME = {".m4b": "audio/mp4", ".m4a": "audio/mp4", ".mp3": "audio/mpeg"}

    async def file(self, request):
        fid = request.match_info["file"]
        if p := self.on_disk.get(fid):
            return web.FileResponse(p, headers={"Content-Type": self.MIME.get(p.suffix, "application/octet-stream")})
        for (_, _), (_, files, _) in self.cat["manifests"].items():
            for i, (f, _, size) in enumerate(files):
                if f == fid:
                    return self._media(request, size, hash(fid) % 200, fid)
        return web.json_response({"error": "nf"}, status=404)

    async def authors(self, request):
        works = self.works_for(request["user"])
        seen: dict[str, dict] = {}
        for w in works:
            for a in w["authors"]:
                seen.setdefault(a["id"], {"id": a["id"], "name": a["name"], "book_count": 0})["book_count"] += 1
        items = list(seen.values())
        return web.json_response({"items": items, "total": len(items), "limit": 1000, "offset": 0})

    async def series(self, request):
        """Like bookdoe: uncertain series only with include_uncertain=true (anything else is false)."""
        show_uncertain = request.query.get("include_uncertain") == "true"
        seen: dict[str, dict] = {}
        for w in self.works_for(request["user"]):
            for s in w["series"]:
                if show_uncertain or s["id"] not in self.cat["uncertain_series"]:
                    row = seen.setdefault(s["id"], {"id": s["id"], "name": s["name"], "book_count": 0, "available_count": 0})
                    row["book_count"] += 1
                    row["available_count"] += 1
        items = list(seen.values())
        return web.json_response({"items": items, "total": len(items), "limit": 1000, "offset": 0})

    async def favorites(self, request):
        ids = self.cat["favorites"].get(request["user"], [])
        items = [w for i in ids for w in self.works_for(request["user"]) if w["id"] == i]
        return web.json_response({"items": items, "total": len(items), "limit": 500, "offset": 0})

    # ---- progress
    def _row(self, user, work, asset, file_id, pos, percent, dur=None):
        return {"asset_id": asset, "work_id": work, "kind": "audiobook", "file_id": file_id, "position": pos,
                "location": None, "percent": percent, "updated_at": 1700000100.0, "device_id": "d",
                "client_updated_at": 1700000100.0, "duration": dur}

    def seed_progress(self, user, work, asset, file_id, pos, percent=0.5):
        self.progress[user][asset] = self._row(user, work, asset, file_id, pos, percent)

    async def progress_all(self, request):
        return web.json_response({"items": list(self.progress[request["user"]].values())})

    async def progress_one(self, request):
        return web.json_response({"progress": self.progress[request["user"]].get(request.match_info["asset"])})

    async def progress_put(self, request):
        b, user = await request.json(), request["user"]
        asset = request.match_info["asset"]
        work = next((w["id"] for w in self.cat["works"] if any(a["id"] == asset for a in w["assets"])), "?")
        old, at = self.progress[user].get(asset), b.get("client_updated_at")
        # bookdoe's conflict rule (docs/PLAYER_API.md "Conflict rule"): an update no newer than the stored one is stale
        if old and at is not None and old.get("client_updated_at") is not None and at <= old["client_updated_at"]:
            return web.json_response({**old, "applied": False, "finished": (old.get("percent") or 0) >= 0.995})
        row = self._row(user, work, asset, b["file_id"], b["position"], b.get("percent"), b.get("duration"))
        self.progress[user][asset] = {**row, "client_updated_at": at}
        return web.json_response({**row, "applied": True})

    async def progress_delete(self, request):
        self.progress[request["user"]].pop(request.match_info["asset"], None)
        return web.Response(status=204)

    async def cont(self, request):
        items = []
        for asset, row in self.progress[request["user"]].items():
            w = next(x for x in self.cat["works"] if x["id"] == row["work_id"])
            items.append({**row, "title": w["title"], "sort_title": w["title"], "has_cover": True, "authors": ""})
        if request.query.get("kind") != "ebook":  # like bookdoe: podcast episodes ride along with kind=audiobook
            show = self.cat["show"]
            for s in show["seasons"]:
                for e in s["episodes"]:
                    st = self.episodes[request["user"]].get(e["id"])
                    if st and st["position"] and not st["played"]:
                        items.append({"kind": "podcast", "episode_id": e["id"], "show_id": show["id"],
                                      "show_title": show["title"], "title": e["title"], "season_number": s["number"],
                                      "is_extras": False, "duration_seconds": e["duration_seconds"],
                                      "position_seconds": st["position"], "updated_at": st.get("at", 1700000050.0)})
        items.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
        return web.json_response({"items": items})

    async def show_next(self, request):
        if request.match_info["show"] != "sh-1":
            return web.json_response({"error": "nf"}, status=404)
        for s in self._show(request["user"])["seasons"]:
            for e in s["episodes"]:
                if not e["played"] and not e["missing"]:
                    return web.json_response({"episode": {"id": e["id"], "title": e["title"]}})
        return web.json_response({"episode": None})

    # ---- podcasts
    def _show(self, user):
        import copy
        show = copy.deepcopy(self.cat["show"])
        for s in show["seasons"]:
            for e in s["episodes"]:
                st = self.episodes[user].get(e["id"])
                if st:
                    e["played"], e["position_seconds"] = st["played"], st["position"]
        return show

    async def podcasts(self, request):
        s = self.cat["show"]
        return web.json_response({"shows": [{"id": s["id"], "title": s["title"], "cover_url": s["cover_url"],
                                             "season_count": 1, "has_extras": False}]})

    async def show(self, request):
        if request.match_info["show"] != "sh-1":
            return web.json_response({"error": "nf"}, status=404)
        return web.json_response(self._show(request["user"]))

    async def ep_audio(self, request):
        return self._media(request, 6000, 77)

    async def ep_progress(self, request):
        b = await request.json()
        ep = request.match_info["ep"]
        played = b["position_seconds"] >= 57
        self.episodes[request["user"]][ep] = {"position": b["position_seconds"], "played": played, "at": time.time()}
        return web.json_response({"ok": True})

    async def ep_played(self, request):
        ep = request.match_info["ep"]
        st = self.episodes[request["user"]].setdefault(ep, {"position": 0})
        st["played"] = True
        return web.json_response({"ok": True})

    async def ep_unplayed(self, request):
        self.episodes[request["user"]][request.match_info["ep"]] = {"position": 0, "played": False}
        return web.json_response({"ok": True})

    # ---- helpers for assertions
    def writes(self, method: str | None = None) -> list[dict]:
        return [r for r in self.requests if r["m"] in ("PUT", "POST", "DELETE", "PATCH") and (method is None or r["m"] == method)]
