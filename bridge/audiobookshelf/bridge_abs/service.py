"""The bridge logic for one bridge user: bookdoe data in, Audiobookshelf objects out, progress back.

Rules that matter:
- A broken item never breaks a list: `_guard` logs it and the item is skipped.
- Durations: bookdoe's value when present, else the ffprobe measurement cached on disk (Prober).
- Progress: positions come from bookdoe (`file_id` + seconds into it, mapped onto the whole book);
  writes go back for this user's token; a finished book is saved as 100 % (a device token cannot
  mark a book finished in bookdoe).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import struct
import time
from collections.abc import Awaitable
from typing import TypeVar
from urllib.parse import unquote

import aiohttp

from . import mapping as M
from .bookdoe import P, Bookdoe, NotFound
from .config import Config, UserConfig
from .separate import Separation
from .store import Store

log = logging.getLogger("bridge")
T = TypeVar("T")
FINISHED_PERCENT = 0.999
# Music Assistant reports whole seconds (59 for a 60.03 s book), so a position this close to the end is the end.
FINISHED_TAIL = 3.0
_UNSET = object()
WORKS_TTL = 15.0  # seconds a new bookdoe book can stay invisible to the bridge (README documents it)
FAVORITES = "col-favorites"  # the one collection: this user's bookdoe favourites


class Prober:
    """Measures durations with ffprobe, once per file, and keeps them on disk.

    ffprobe never sees a bookdoe or bridge credential: it reads a loopback URL with a random one-time
    key that the bridge serves by forwarding to bookdoe."""

    RETRY_AFTER = 3600.0

    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store
        self.keys: dict[str, tuple[Bookdoe, str]] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.failed: dict[str, float] = {}
        self.base_url = cfg.probe_base or f"http://127.0.0.1:{cfg.port}"
        self._sem = asyncio.Semaphore(max(1, cfg.probe_concurrency))

    def ensure(self, bd: Bookdoe, f: dict) -> asyncio.Task | None:
        fid = f["id"]
        if fid in self.store.files:
            return None
        if time.time() - self.failed.get(fid, 0) < self.RETRY_AFTER:
            return None
        if fid not in self.tasks:
            self.tasks[fid] = asyncio.ensure_future(self._probe(bd, f))
        return self.tasks[fid]

    # ffprobe attempts: the container duration, then the stream durations, then a deeper look into the file
    ATTEMPTS = (
        ("-show_entries", "format=duration:stream=duration"),
        ("-analyzeduration", "100M", "-probesize", "100M", "-show_entries", "format=duration:stream=duration"),
    )

    UNREADABLE = "Invalid data found when processing input"

    @staticmethod
    def parse_duration(out: str) -> float:
        """The longest positive number ffprobe printed: "N/A" lines, blanks and a trailing comma are ignored
        (an empty output used to be an IndexError, and a leading "N/A" a ValueError)."""
        found = []
        for tok in out.replace(",", "\n").split():
            try:
                v = float(tok)
            except ValueError:
                continue
            if v > 0 and v != float("inf"):
                found.append(v)
        if not found:
            raise ValueError("no duration")
        return max(found)

    async def _run(self, key: str, args: tuple[str, ...]) -> tuple[str, str]:
        proc = await asyncio.create_subprocess_exec(
            self.cfg.ffprobe, "-v", "error", *args, "-of", "csv=p=0", f"{self.base_url}/bridge/probe/{key}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self.cfg.probe_timeout)
        except TimeoutError:
            proc.kill()
            raise
        return out.decode(errors="replace"), err.decode(errors="replace")

    async def _estimate(self, key: str) -> float | None:
        """Last resort (#789): size * 8 / bit rate, for files that carry no duration at all. Exact for constant
        bit rate, close for variable; better than a book that cannot be played or mapped."""
        try:
            out, _ = await self._run(key, ("-show_entries", "format=size,bit_rate"))
            size, rate = (float(x) for x in out.strip().split(",")[:2])
        except (OSError, ValueError, TimeoutError):
            return None
        return size * 8 / rate if size > 0 and rate > 0 else None

    async def _range(self, http: aiohttp.ClientSession, key: str, start: int, n: int) -> bytes:
        async with http.get(f"{self.base_url}/bridge/probe/{key}", headers={"Range": f"bytes={start}-{start + n - 1}"}) as r:
            if r.status != 206:  # 200 means Range was ignored; 416 means past the end
                return b""
            return await r.content.read(n)

    async def _mp4_duration(self, key: str) -> float | None:
        """#789: ffmpeg aborts the whole header of some .m4b on a malformed `chpl` chapter atom although the `mvhd`
        (timescale + duration) is valid. Walk the atoms with ranged reads through the probe proxy and read `mvhd`."""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.cfg.probe_timeout)) as http:
                return await self._find_mvhd(http, key, 0, None, top=True)
        except (aiohttp.ClientError, TimeoutError, struct.error, ValueError):
            return None

    async def _find_mvhd(self, http: aiohttp.ClientSession, key: str, pos: int, end: int | None, top: bool) -> float | None:
        for _ in range(256):
            if end is not None and pos + 8 > end:
                return None
            head = await self._range(http, key, pos, 16)
            if len(head) < 8:
                return None
            size, kind = struct.unpack(">I4s", head[:8])
            hdr = 8
            if size == 1:
                if len(head) < 16:
                    return None
                size, hdr = struct.unpack(">Q", head[8:16])[0], 16
            elif size == 0:
                size = (end - pos) if end is not None else 0
            if top and pos == 0 and kind != b"ftyp":
                return None  # not an MP4 at all
            if kind == b"moov" and top:
                return await self._find_mvhd(http, key, pos + hdr, pos + size if size else None, top=False)
            if kind == b"mvhd" and not top:
                body = await self._range(http, key, pos + hdr, 32)
                if body[:1] == b"\x01" and len(body) >= 32:
                    scale, dur = struct.unpack(">IQ", body[20:32])
                elif len(body) >= 20:
                    scale, dur = struct.unpack(">II", body[12:20])
                else:
                    return None
                return dur / scale if scale and dur else None
            if size < hdr:
                return None
            pos += size
        return None

    async def _probe(self, bd: Bookdoe, f: dict) -> None:
        fid, key = f["id"], secrets.token_urlsafe(24)
        self.keys[key] = (bd, f["url"])
        try:
            async with self._sem:
                last = ""
                for args in self.ATTEMPTS:
                    out, err = await self._run(key, args)
                    try:
                        seconds = self.parse_duration(out)
                        break
                    except ValueError:
                        last = (err.strip().splitlines() or [out.strip()[:80] or "no output"])[-1][:200]
                else:
                    seconds = await self._mp4_duration(key)
                    if seconds is not None:
                        log.info("read %s from the mp4 mvhd atom (ffprobe rejects the header): %.1f s", fid, seconds)
                    else:
                        seconds = await self._estimate(key)
                        if seconds is None:
                            raise ValueError(f"ffprobe printed no duration: {last}")
                        log.info("estimated %s from size and bit rate (no container duration): %.1f s", fid, seconds)
            self.store.set_file_duration(fid, seconds)
            log.info("probed %s: %.1f s", fid, seconds)
        except (OSError, ValueError, TimeoutError) as exc:
            self.failed[fid] = time.time()
            if self.UNREADABLE in str(exc):
                # #789: the bytes are not audio ffmpeg can parse (corrupt, truncated or a codec it rejects): a
                # property of the file, not a fault of the bridge. The book keeps no duration; retried hourly.
                log.info("file %s is not readable audio (%s), left without a duration", fid, exc)
                return
            log.warning("could not measure the duration of file %s (%s: %s)", fid, type(exc).__name__, exc)
        finally:
            self.keys.pop(key, None)
            self.tasks.pop(fid, None)


class Account:
    def __init__(self, user: UserConfig, bd: Bookdoe, store: Store, prober: Prober, cfg: Config):
        self.name, self.bd, self.store, self.prober, self.cfg = user.name, bd, store, prober, cfg
        self.user_id = f"user-{user.name.lower()}"
        self.separation = Separation(user.name, user.title_prefix) if user.separate_items else None
        self.show_uncertain_series = user.show_uncertain_series
        self.unsent: dict[str, float] = {}  # session id -> last position bookdoe did not accept yet

    # ------------------------------------------------------------------ helpers
    async def _guard(self, what: str, aw: Awaitable[T]) -> T | None:
        """One broken item must not break the list it is in."""
        try:
            return await aw
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - deliberate: skip and log
            if isinstance(exc, NotFound):
                log.info("%s: not found in bookdoe, skipped", what)
            else:
                log.warning("%s skipped: %s: %s", what, type(exc).__name__, exc)
            return None

    # ------------------------------------------------------------------ catalogue
    async def works(self) -> list[dict]:
        out, off = [], 0
        while True:
            page = await self.bd.get(f"{P}/library?kind=audiobook&limit=200&offset={off}", ttl=WORKS_TTL)
            out += page["items"]
            off += 200
            if off >= page["total"] or not page["items"]:
                return await self.shown(out)

    async def visible_series(self) -> set[str]:
        """Ids of the series this user is shown: bookdoe's series list, which leaves out uncertain series (one
        book whose only series evidence is uncertain or rejected) unless SHOW_UNCERTAIN_SERIES is on."""
        flag = "true" if self.show_uncertain_series else "false"
        ids: set[str] = set()
        off = 0
        while True:  # bookdoe drops series without an owned book from a page, so only `total` ends the loop
            page = await self.bd.get(f"{P}/series?include_uncertain={flag}&limit=1000&offset={off}", ttl=60)
            ids |= {s["id"] for s in page["items"]}
            off += 1000
            if off >= page["total"]:
                return ids

    async def shown(self, works: list[dict]) -> list[dict]:
        """The works with every series this user is not shown taken off (see visible_series)."""
        keep = await self.visible_series()
        return [w if all(s["id"] in keep for s in w.get("series") or [])
                else {**w, "series": [s for s in w["series"] if s["id"] in keep]} for w in works]

    @staticmethod
    def audiobook_asset(w: dict) -> dict | None:
        return next((x for x in w.get("assets", []) if x.get("kind") == "audiobook" and x.get("readable")), None)

    async def book_items(self) -> list[tuple[dict, dict]]:
        res = []
        for w in await self.works():
            if a := self.audiobook_asset(w):
                res.append((w, a))
        return res

    async def work_detail(self, work: str) -> dict:
        return (await self.shown([await self.bd.get(f"{P}/library/{work}", ttl=60)]))[0]

    def updated_of(self, w: dict, asset_id: str) -> float | None:
        learned = (self.store.assets.get(asset_id) or {}).get("at")
        return max(filter(None, [w.get("updated_at"), learned]), default=None)

    async def manifest(self, item_id: str) -> dict:
        work, asset = M.split_book(item_id)
        return await self.bd.get(f"{P}/audio/{work}/{asset}", ttl=30)

    async def durations(self, m: dict, probe: bool = True) -> list[float | None]:
        def known() -> list[float | None]:
            out = []
            for f in m["files"]:
                d = f.get("duration_seconds")
                out.append(float(d) if d and d > 0 else self.store.files.get(f["id"]))
            return out

        durs = known()
        if probe and any(d is None for d in durs):
            tasks = [t for f, d in zip(m["files"], durs, strict=True) if d is None
                     and (t := self.prober.ensure(self.bd, f))]
            if tasks:
                await asyncio.wait(tasks, timeout=self.cfg.probe_wait)
                durs = known()
        return durs

    @staticmethod
    def mappable(durs: list[float | None]) -> bool:
        return len(durs) == 1 or all(d is not None for d in durs)

    def _note_total(self, asset_id: str, durs: list[float | None]) -> float:
        total = sum(d or 0.0 for d in durs)
        if durs and all(d is not None for d in durs) and total > 0:
            self.store.note_asset(asset_id, total)
        return total

    def _minified_duration(self, a: dict) -> float:
        return float(a.get("duration_seconds") or (self.store.assets.get(a["id"]) or {}).get("duration") or 0.0)

    def book_minified(self, w: dict, a: dict) -> dict:
        return M.book_minified(w, a, self.updated_of(w, a["id"]), self._minified_duration(a))

    async def book_expanded(self, w: dict, a: dict, url_for=None, probe: bool = True) -> dict:
        item_id = f"{w['id']}_{a['id']}"
        m = await self.manifest(item_id)
        durs = await self.durations(m, probe)
        url_for = url_for or (lambda i: f"/bridge/media/{item_id}/{i}")
        tracks, afiles, total = M.track_list(m["files"], durs, m.get("format"), url_for)
        total = self._note_total(a["id"], durs) or total
        return M.book_expanded(w, a, self.updated_of(w, a["id"]), tracks, afiles, total, M.chapters_of(m, tracks))

    async def find_book(self, item_id: str) -> tuple[dict, dict]:
        work, asset = M.split_book(item_id)
        w = await self.work_detail(work)
        a = next((x for x in w.get("assets", []) if x["id"] == asset), None)
        if not a:
            raise NotFound(item_id)
        return w, a

    async def library_items(self, lib: str, flt: str = "") -> list[dict]:
        if lib == M.LIB_BOOKS:
            items = await self.book_items()
            if flt.startswith("narrators."):
                want = _filter_value(flt.split(".", 1)[1])
                items = [(w, a) for w, a in items if any(want in (n["id"], n["name"]) for n in w.get("narrators") or [])]
            return [b for w, a in items if (b := await self._guard(f"book {w.get('id')}", _wrap(self.book_minified, w, a)))]
        if lib == M.LIB_PODS:
            shows = (await self.bd.get(f"{P}/podcasts", ttl=60))["shows"]
            return [p for s in shows if (p := await self._guard(f"podcast {s.get('id')}", self._podcast_minified(s)))]
        raise NotFound(lib)

    async def _podcast_minified(self, s: dict) -> dict:
        detail = await self.bd.get(f"{P}/podcasts/shows/{s['id']}", ttl=30)
        return M.podcast_minified(s, len(self.episodes_of(detail)))

    @staticmethod
    def episodes_of(show: dict) -> list[dict]:
        return [e for s in show.get("seasons", []) for e in s.get("episodes", []) if not e.get("missing")]

    async def items_batch(self, ids: list[str]) -> list[dict]:
        out = []
        for i in ids:
            if i.startswith("pod_"):
                it = await self._guard(f"podcast {i}", self.podcast_expanded(i[4:]))
            else:
                it = await self._guard(f"book {i}", self._book_by_id(i))
            if it:
                out.append(it)
        return out

    async def _book_by_id(self, item_id: str) -> dict:
        w, a = await self.find_book(item_id)
        return await self.book_expanded(w, a)

    async def podcast_expanded(self, show_id: str) -> dict:
        show = await self.bd.get(f"{P}/podcasts/shows/{show_id}", ttl=30)
        eps = []
        for s in show.get("seasons", []):
            for e in s.get("episodes", []):
                if not e.get("missing"):
                    eps.append(M.episode_expanded(show, e, s, f"/bridge/media-ep/{e['id']}"))
        return M.podcast_expanded(show, eps)

    async def item(self, item_id: str) -> dict:
        if item_id.startswith("pod_"):
            return await self.podcast_expanded(item_id[4:])
        return await self._book_by_id(item_id)

    # ------------------------------------------------------------------ authors, narrators, series
    async def authors(self) -> list[dict]:
        out, off = [], 0
        while True:
            page = await self.bd.get(f"{P}/authors?limit=1000&offset={off}", ttl=60)
            out += page["items"]
            off += 1000
            if off >= page["total"] or not page["items"]:
                return out

    async def narrators(self) -> list[dict]:
        seen: dict[str, dict] = {}
        for w, _ in await self.book_items():
            for n in w.get("narrators") or []:
                seen.setdefault(n["id"], {"id": n["id"], "name": n["name"], "numBooks": 0})["numBooks"] += 1
        return list(seen.values())

    async def series_groups(self) -> dict[str, dict]:
        """series id -> {id, name, books: [(position, work, asset)]}, built from the catalogue (no per-series calls)."""
        groups: dict[str, dict] = {}
        for w, a in await self.book_items():
            for s in w.get("series") or []:
                g = groups.setdefault(s["id"], {"id": s["id"], "name": s["name"], "books": []})
                g["books"].append((s.get("position"), w, a))
        for g in groups.values():
            g["books"].sort(key=lambda b: _seq(b[0]))
        return groups

    def _series_obj(self, g: dict) -> dict:
        return {"id": g["id"], "name": g["name"], "description": None, "addedAt": M.START_MS, "updatedAt": M.START_MS}

    def _series_books(self, g: dict) -> list[dict]:
        """The series' books in reading order, each with its place in `media.metadata.series` (as ABS does)."""
        out = []
        for pos, w, a in g["books"]:
            b = self.book_minified(w, a)
            b["media"]["metadata"]["series"] = {"id": g["id"], "name": g["name"], "sequence": pos}
            out.append(b)
        return out

    async def library_series(self) -> list[dict]:
        out = []
        for g in (await self.series_groups()).values():
            out.append({"id": g["id"], "name": g["name"], "nameIgnorePrefix": g["name"],
                        "books": self._series_books(g), "addedAt": M.START_MS, "totalDuration": 0})
        return sorted(out, key=lambda s: s["name"].lower())

    async def series_detail(self, sid: str, progress: bool) -> dict:
        g = (await self.series_groups()).get(sid)
        if not g:
            raise NotFound(sid)
        d = self._series_obj(g) | {"books": self._series_books(g)}
        if progress:
            ids = [f"{w['id']}_{a['id']}" for _, w, a in g["books"]]
            finished = [i for i, (_, w, _a) in zip(ids, g["books"], strict=True) if w.get("read_status") == "finished"]
            d["progress"] = {"libraryItemIds": ids, "libraryItemIdsFinished": finished,
                             "isFinished": bool(ids) and len(finished) == len(ids)}
        return d

    async def author_detail(self, aid: str, items: bool, series: bool) -> dict:
        a = next((x for x in await self.authors() if x["id"] == aid), None)
        if not a:
            raise NotFound(aid)
        d = M.author_obj(a)
        if items or series:
            books, off = [], 0
            while True:
                page = await self.bd.get(f"{P}/library?kind=audiobook&author_id={aid}&limit=200&offset={off}", ttl=60)
                books += page["items"]
                off += 200
                if off >= page["total"] or not page["items"]:
                    break
            pairs = [(w, ab) for w in await self.shown(books) if (ab := self.audiobook_asset(w))]
            d["libraryItems"] = [self.book_minified(w, ab) for w, ab in pairs]
            if series:
                groups: dict[str, dict] = {}
                for w, ab in pairs:
                    for s in w.get("series") or []:
                        g = groups.setdefault(s["id"], {"id": s["id"], "name": s["name"], "items": []})
                        g["items"].append((s.get("position"), self.book_minified(w, ab)))
                for g in groups.values():
                    g["items"] = [b for _, b in sorted(g["items"], key=lambda x: _seq(x[0]))]
                d["series"] = list(groups.values())
        return d

    # ------------------------------------------------------------------ collections, search
    async def favorite_ids(self) -> list[str]:
        out, off = [], 0
        while True:
            page = await self.bd.get(f"{P}/favorites?limit=500&offset={off}", ttl=30)
            out += [w["id"] for w in page["items"]]
            off += 500
            if off >= page["total"] or not page["items"]:
                return out

    async def collections(self, lib: str) -> list[dict]:
        """One collection per user: their bookdoe favourites that have an audiobook (newest favourite first)."""
        if lib != M.LIB_BOOKS:
            return []
        c = await self._guard("favorites collection", self.collection(FAVORITES))
        return [c] if c and c["books"] else []

    async def collection(self, cid: str) -> dict:
        if cid != FAVORITES:
            raise NotFound(cid)
        by_work = {w["id"]: (w, a) for w, a in await self.book_items()}
        pairs = [by_work[i] for i in await self.favorite_ids() if i in by_work]
        books = [b for w, a in pairs if (b := await self._guard(f"book {w['id']}", self.book_expanded(w, a, probe=False)))]
        return {"id": FAVORITES, "libraryId": M.LIB_BOOKS, "userId": self.user_id, "name": "Favorites",
                "description": "Your favourites in bookdoe", "cover": None, "coverFullPath": None, "books": books,
                "lastUpdate": M.START_MS, "createdAt": M.START_MS}

    async def search(self, lib: str, q: str, limit: int) -> dict:
        """ABS library search: books whose title, author, narrator or series contains `q` (case-insensitive),
        plus the matching authors, narrators and series. Every list holds at most `limit` entries."""
        needle = q.strip().casefold()
        if lib == M.LIB_PODS:
            shows = (await self.bd.get(f"{P}/podcasts", ttl=60))["shows"]
            hits = [s for s in shows if needle in s["title"].casefold()][:limit]
            pods = [{"libraryItem": p, "matchKey": "title", "matchText": s["title"]}
                    for s in hits if (p := await self._guard(f"podcast {s.get('id')}", self._podcast_minified(s)))]
            return {"podcast": pods, "tags": [], "genres": []}
        if lib != M.LIB_BOOKS:
            raise NotFound(lib)
        items = await self.book_items()
        found: list[tuple[dict, dict, str, str]] = []
        authors: dict[str, dict] = {}
        narrators: dict[str, dict] = {}
        for w, a in items:
            fields = [("title", w["title"])] + [("authors", x["name"]) for x in w.get("authors") or []] \
                + [("narrators", x["name"]) for x in w.get("narrators") or []] \
                + [("series", x["name"]) for x in w.get("series") or []]
            hit = next(((k, v) for k, v in fields if needle in v.casefold()), None)
            if hit:
                found.append((w, a, *hit))
            for x in w.get("authors") or []:
                if needle in x["name"].casefold():
                    authors.setdefault(x["id"], {**x, "n": 0})["n"] += 1
            for x in w.get("narrators") or []:
                if needle in x["name"].casefold():
                    narrators.setdefault(x["name"], {"name": x["name"], "numBooks": 0})["numBooks"] += 1
        books = []
        for w, a, key, text in found[:limit]:
            if b := await self._guard(f"book {w['id']}", self.book_expanded(w, a, probe=False)):
                books.append({"libraryItem": b, "matchKey": key, "matchText": text})
        groups = [g for g in (await self.series_groups()).values() if needle in g["name"].casefold()]
        series = [{"series": self._series_obj(g), "books": self._series_books(g)}
                  for g in sorted(groups, key=lambda g: g["name"].casefold())[:limit]]
        return {"book": books, "authors": [M.author_obj(x, x["n"]) for x in list(authors.values())[:limit]],
                "narrators": list(narrators.values())[:limit], "series": series, "tags": [], "genres": []}

    # ------------------------------------------------------------------ progress
    async def book_progress(self, item_id: str, with_probe: bool = False, row: dict | None | object = _UNSET,
                            by_id: dict[str, dict] | None = None) -> dict | None:
        """`row` and `by_id` let a caller that already holds bookdoe's progress rows and works skip the reads."""
        work, asset = M.split_book(item_id)
        if row is _UNSET:
            row = (await self.bd.get(f"{P}/progress/{asset}", ttl=5)).get("progress")
        w = (by_id if by_id is not None else {x["id"]: x for x in await self.works()}).get(work, {})
        finished = w.get("read_status") == "finished"
        if not row and not finished:
            return None
        if not row and (a := next((x for x in w.get("assets", []) if x.get("id") == asset), None)) \
                and (known := self._minified_duration(a)):
            return M.progress_obj(item_id, item_id, None, known, known, True, None)  # no manifest needed
        m = await self.manifest(item_id)
        durs = await self.durations(m, probe=with_probe)
        total = sum(d or 0.0 for d in durs) if self.mappable(durs) else 0.0
        total = total or float((self.store.assets.get(asset) or {}).get("duration") or 0.0)
        cur = 0.0
        if row:
            pos = float(row.get("position") or 0)
            if self.mappable(durs):
                for f, d in zip(m["files"], durs, strict=True):
                    if f["id"] == row.get("file_id"):
                        cur += pos
                        break
                    cur += d or 0.0
            elif total and row.get("percent") is not None:
                cur = float(row["percent"]) * total
            finished = finished or (row.get("percent") or 0) >= FINISHED_PERCENT
        if finished and total:
            cur = total
        return M.progress_obj(item_id, item_id, None, cur, total or None, finished, (row or {}).get("updated_at"))

    async def episode_progress(self, show_id: str, ep_id: str) -> dict | None:
        show = await self.bd.get(f"{P}/podcasts/shows/{show_id}", ttl=5)
        e = next((x for x in self.episodes_of(show) if x["id"] == ep_id), None)
        if not e:
            raise NotFound(ep_id)
        return self._episode_progress_of(show_id, e, None)

    @staticmethod
    def _episode_progress_of(show_id: str, e: dict, updated: float | None) -> dict | None:
        if not e.get("played") and not e.get("position_seconds"):
            return None
        # bookdoe dates only the in-progress episodes (/continue); an unknown time is 0, not "now"
        return M.progress_obj("ep_" + e["id"], M.pod_id(show_id), e["id"], float(e.get("position_seconds") or 0),
                              e.get("duration_seconds"), bool(e.get("played")), updated or e.get("updated_at") or 0)

    async def all_progress(self) -> list[dict]:
        """Every progress entry, from the few bookdoe reads that cover the whole shelf (not one per book)."""
        rows = (await self.bd.get(f"{P}/progress", ttl=5))["items"]
        by_id = {w["id"]: w for w in await self.works()}
        sem = asyncio.Semaphore(8)

        async def bounded(what: str, aw):
            async with sem:
                return await self._guard(what, aw)

        jobs, have = [], set()
        for row in rows:
            if row.get("kind") == "audiobook":
                iid = f"{row['work_id']}_{row['asset_id']}"
                have.add(iid)
                jobs.append(bounded(f"progress {row.get('asset_id')}", self.book_progress(iid, row=row, by_id=by_id)))
        for w in by_id.values():  # finished in bookdoe, no position row any more
            if w.get("read_status") == "finished" and (a := self.audiobook_asset(w)) and f"{w['id']}_{a['id']}" not in have:
                iid = f"{w['id']}_{a['id']}"
                jobs.append(bounded(f"progress {iid}", self.book_progress(iid, row=None, by_id=by_id)))
        stamps = {r["episode_id"]: r.get("updated_at") for r in await self._continue_rows() if r.get("kind") == "podcast"
                  and r.get("episode_id")}

        async def show_progress(s: dict) -> list[dict]:
            show = await self.bd.get(f"{P}/podcasts/shows/{s['id']}", ttl=30)
            return [p for e in self.episodes_of(show) if (p := self._episode_progress_of(s["id"], e, stamps.get(e["id"])))]

        shows = (await self.bd.get(f"{P}/podcasts", ttl=60))["shows"]
        books = await asyncio.gather(*jobs)
        pods = await asyncio.gather(*(bounded(f"podcast progress {s.get('id')}", show_progress(s)) for s in shows))
        return [p for p in books if p] + [p for ps in pods for p in ps or []]

    async def write_book_position(self, item_id: str, cur: float, finished: bool = False, at: float | None = None) -> bool:
        """Save a position in the whole book as (file, seconds into it). Finished is saved as 100 %.

        `at` is when the client made the update (its own clock; now when it sent none). bookdoe's conflict
        rule judges by it: the latest update wins and a finish is never cleared by an older one. False when
        nothing was saved (unmappable, or bookdoe kept a newer state)."""
        work, asset = M.split_book(item_id)
        m = await self.manifest(item_id)
        files = m["files"]
        durs = await self.durations(m)
        if not self.mappable(durs):
            log.warning("progress for %s not saved: a multi-file book without file durations", item_id)
            return False
        total = sum(d or 0.0 for d in durs)
        if finished:
            cur = total
        off, idx = 0.0, 0
        for idx, d in enumerate(durs):  # noqa: B007 - idx is used after the loop
            if d is None or cur < off + d or idx == len(durs) - 1:
                break
            off += d
        pos = max(0.0, cur - off)
        if finished and durs[idx] is not None:
            pos = durs[idx]
        body = {"asset_id": asset, "file_id": files[idx]["id"], "position": round(pos, 3), "duration": durs[idx],
                "percent": 1.0 if finished else (round(min(1.0, cur / total), 4) if total else None),
                "device_id": "ma-bridge", "client_updated_at": time.time() if at is None else at}
        res = await self.bd.send("PUT", f"{P}/progress/{asset}", body)
        if res.get("applied") is False:
            log.info("progress for %s not applied: bookdoe holds a newer%s state", item_id, " finished" if res.get("finished") else "")
            return False
        return True

    async def write_episode_position(self, ep: str, cur: float, at: float | None = None) -> None:
        await self.bd.send("POST", f"{P}/podcasts/episodes/{ep}/progress",
                           {"position_seconds": cur, "client_updated_at": time.time() if at is None else at})

    async def patch_progress(self, item: str, ep: str | None, b: dict) -> bool:
        at = client_time(b.get("lastUpdate"))
        if ep:
            self.store.note_show(item[4:] if item.startswith("pod_") else item, time.time())
            if b.get("isFinished") is True:
                await self.bd.send("POST", f"{P}/podcasts/episodes/{ep}/played", {})
            elif "currentTime" in b:
                await self.write_episode_position(ep, float(b["currentTime"]), at)
            return True
        if b.get("isFinished") is True:
            return await self.write_book_position(item, 0, finished=True, at=at)
        if "currentTime" in b:
            return await self.write_book_position(item, float(b["currentTime"]), at=at)
        return False

    async def batch_progress(self, updates: list[tuple[str, dict]]) -> None:
        """`PATCH /api/me/progress/batch/update`: queued updates applied oldest first (by `lastUpdate`, else as
        sent). Like Audiobookshelf, one that fails is logged and skipped, the rest still apply."""
        for item, b in sorted(updates, key=lambda u: client_time(u[1].get("lastUpdate")) or 0.0):
            await self._guard(f"batch progress {item}", self.patch_progress(item, b.get("episodeId") or None, b))

    async def sync_local(self, sessions: list[tuple[str, dict]]) -> list[dict]:
        """`POST /api/session/local(-all)`: sessions a client played offline, each carrying its final position and
        `updatedAt`. Applied oldest first; each answers `{id, success, progressSynced}` (Audiobookshelf's shape):
        `progressSynced` is false when bookdoe already holds a newer state (latest wins). Answers in the order sent."""
        out: list[dict] = [{}] * len(sessions)
        for n in sorted(range(len(sessions)), key=lambda k: client_time(sessions[k][1].get("updatedAt")) or 0.0):
            item, s = sessions[n]
            res = {"id": s.get("id"), "success": True, "progressSynced": False}
            ep, at = s.get("episodeId") or None, client_time(s.get("updatedAt"))
            try:
                cur, dur = float(s.get("currentTime") or 0), float(s.get("duration") or 0)
                if ep:
                    self.store.note_show(item[4:], time.time())
                    await self.write_episode_position(ep, cur, at)
                    res["progressSynced"] = True
                else:
                    res["progressSynced"] = await self.write_book_position(
                        item, cur, finished=bool(dur) and cur >= dur - FINISHED_TAIL, at=at)
            except asyncio.CancelledError:
                raise
            except NotFound:
                res.update(success=False, error="Media item not found")
            except Exception as exc:  # noqa: BLE001 - one session's failure is its own answer, not the batch's
                log.warning("local session %s not synced: %s: %s", s.get("id"), type(exc).__name__, exc)
                res.update(success=False, error=str(exc) or type(exc).__name__)
            out[n] = res
        return out

    async def delete_progress(self, pid: str) -> None:
        if pid.startswith("ep_"):
            await self.bd.send("POST", f"{P}/podcasts/episodes/{pid[3:]}/unplayed", {})
        else:
            work, asset = M.split_book(pid)
            await self.work_detail(work)  # only for a book on this user's shelf (bookdoe answers 404 otherwise)
            await self.bd.send("DELETE", f"{P}/progress/{asset}")

    # ------------------------------------------------------------------ home shelves
    async def _continue_rows(self) -> list[dict]:
        # bookdoe's ?kind=audiobook returns podcast episode rows too (kind "podcast"), newest first
        return (await self.bd.get(f"{P}/continue?kind=audiobook", ttl=5)).get("items", [])

    async def continue_items(self) -> list[dict]:
        """Books in progress (the Music Assistant shelf)."""
        by_id = {w["id"]: w for w in await self.works()}
        out = []
        for r in await self._continue_rows():
            w = by_id.get(r.get("work_id")) if r.get("kind") != "podcast" else None
            a = self.audiobook_asset(w) if w else None
            if w and a and a["id"] == r.get("asset_id"):
                out.append(self.book_minified(w, a))
        return out

    async def items_in_progress(self) -> list[dict]:
        """Books and podcast episodes in progress, most recent first (bookdoe's updated_at), in the
        Audiobookshelf shape: a podcast is its show with `recentEpisode`. With no episode in progress the
        most recently listened show comes with its next unplayed episode as `recentEpisode`."""
        rows = await self._continue_rows()
        by_id = {w["id"]: w for w in await self.works()}
        entries: list[tuple[float, dict]] = []
        for r in rows:
            at = float(r.get("updated_at") or 0)
            if r.get("kind") == "podcast":
                if r.get("show_id") and r.get("episode_id") and (it := await self._guard(
                        f"podcast episode {r['episode_id']}", self._podcast_item(r["show_id"], r["episode_id"], at))):
                    entries.append((at, it))
                    self.store.note_show(r["show_id"], at)
                continue
            w = by_id.get(r.get("work_id"))
            a = self.audiobook_asset(w) if w else None
            if w and a and a["id"] == r.get("asset_id"):
                entries.append((at, self.book_minified(w, a)))
        if not any(it["mediaType"] == "podcast" for _, it in entries) and (last := self.store.last_show):
            if it := await self._guard(f"podcast {last['show']}", self._podcast_next(last["show"], last["at"])):
                entries.append((last["at"], it))
        entries.sort(key=lambda e: e[0], reverse=True)
        return [it for _, it in entries]

    async def _podcast_item(self, show_id: str, ep_id: str, at: float) -> dict:
        show = await self.bd.get(f"{P}/podcasts/shows/{show_id}", ttl=30)
        for s in show.get("seasons", []):
            for e in s.get("episodes", []):
                if e["id"] == ep_id and not e.get("missing"):
                    it = M.podcast_minified(show, len(self.episodes_of(show)))
                    it["recentEpisode"] = M.episode_expanded(show, e, s, f"/bridge/media-ep/{e['id']}")
                    it["progressLastUpdate"] = M.ms(at)
                    return it
        raise NotFound(ep_id)

    async def _podcast_next(self, show_id: str, at: float) -> dict | None:
        nxt = (await self.bd.get(f"{P}/podcasts/shows/{show_id}/next", ttl=5)).get("episode")
        return await self._podcast_item(show_id, nxt["id"], at) if nxt else None

    async def shelves(self, limit: int) -> list[dict]:
        shelves = []
        cont = (await self._guard("continue shelf", self.continue_items())) or []
        if cont:
            shelves.append({"id": "continue-listening", "label": "Continue Listening", "labelStringKey": "LabelContinueListening",
                            "type": "book", "entities": cont[:limit], "total": len(cont)})
        items = sorted(await self.book_items(), key=lambda p: p[0].get("updated_at") or 0, reverse=True)[:limit]
        if items:
            shelves.append({"id": "recently-added", "label": "Recently Added", "labelStringKey": "LabelRecentlyAdded",
                            "type": "book", "entities": [self.book_minified(w, a) for w, a in items], "total": len(items)})
        return shelves

    # ------------------------------------------------------------------ playback sessions
    async def open_session(self, item: str, ep: str | None, body: dict) -> dict:
        key = secrets.token_urlsafe(24)
        sid = "brs_" + secrets.token_hex(16)  # 128 bits: /public/session/<sid>/track/<n> takes it as the credential
        s = await self._session_parts(item, ep, key)
        p = await (self.episode_progress(item[4:], ep) if ep else self.book_progress(item, with_probe=True))
        start = float((p or {}).get("currentTime") or 0)
        if ep:
            self.store.note_show(item[4:], time.time())
        if p and p.get("isFinished") and not ep:
            start = 0.0  # a finished book starts over
        now = time.time()
        device = body.get("deviceInfo") or {}
        for old, rec in list(self.store.sessions.items()):  # like Audiobookshelf: one open session per device id
            if rec["user"] == self.name and device.get("deviceId") and (rec.get("device") or {}).get("deviceId") == device["deviceId"]:
                self.store.drop_session(old)
        self.store.put_session(sid, {"user": self.name, "item": item, "ep": ep, "key": key, "created": now,
                                     "updated": now, "start": start, "duration": s["duration"],
                                     "device": device, "player": body.get("mediaPlayer") or "unknown"})
        log.info("session %s... opened by %s for %s", sid[:8], self.name, item)
        return self._session_obj(sid, self.store.sessions[sid], s)

    async def _session_parts(self, item: str, ep: str | None, key: str) -> dict:
        if ep:
            show = await self.bd.get(f"{P}/podcasts/shows/{item[4:]}", ttl=5)
            e = next((x for x in self.episodes_of(show) if x["id"] == ep), None)
            if not e:
                raise NotFound(ep)
            exp = M.episode_expanded(show, e, None, f"/bridge/stream/{key}/0")
            return {"tracks": [exp["audioTrack"]], "duration": exp["duration"], "title": e["title"],
                    "author": show["title"], "mtype": "podcast", "chapters": []}
        w, a = await self.find_book(item)
        m = await self.manifest(item)
        durs = await self.durations(m)
        tracks, _, total = M.track_list(m["files"], durs, m.get("format"), lambda i: f"/bridge/stream/{key}/{i}")
        total = self._note_total(a["id"], durs) or total
        return {"tracks": tracks, "duration": total, "title": w["title"], "mtype": "book",
                "author": ", ".join(x["name"] for x in w.get("authors") or []), "chapters": M.chapters_of(m, tracks)}

    def _session_obj(self, sid: str, rec: dict, s: dict) -> dict:
        return M.session_obj(sid, self.user_id, rec["item"], rec["ep"], s["mtype"], s["duration"], s["title"], s["author"],
                             s["tracks"], rec.get("start", 0.0), rec.get("device") or {}, rec.get("player", "unknown"),
                             s["chapters"], rec.get("created"))

    async def session_get(self, sid: str, rec: dict) -> dict:
        s = await self._session_parts(rec["item"], rec["ep"], rec["key"])
        return self._session_obj(sid, rec, s)

    async def session_sync(self, sid: str, rec: dict, b: dict) -> None:
        self.store.touch_session(sid)
        await self._save_position(sid, rec, float(b.get("currentTime") or 0), b)

    async def _save_position(self, sid: str, rec: dict, cur: float, b: dict) -> None:
        for gone in [s for s in self.unsent if s not in self.store.sessions]:
            del self.unsent[gone]
        self.unsent[sid] = cur  # kept until bookdoe accepts it; the next sync or the close retries
        if rec["ep"]:
            self.store.note_show(rec["item"][4:], time.time())
            await self.write_episode_position(rec["ep"], cur)
        else:
            dur = float(rec.get("duration") or b.get("duration") or 0)
            await self.write_book_position(rec["item"], cur, finished=bool(dur) and cur >= dur - FINISHED_TAIL)
        self.unsent.pop(sid, None)

    async def session_close(self, sid: str, rec: dict, b: dict) -> None:
        """Save the final position (the one the close call carries, else one bookdoe has not accepted yet), then end the session.
        When bookdoe is down the session stays open so that a repeated close can still deliver it."""
        if "currentTime" in b:
            await self.session_sync(sid, rec, b)
        elif sid in self.unsent:
            await self._save_position(sid, rec, self.unsent[sid], b)
        self.unsent.pop(sid, None)
        self.store.drop_session(sid)

    async def stream_path(self, rec: dict, n: int) -> str:
        if rec["ep"]:
            if n != 0:
                raise NotFound("track")
            return f"{P}/podcasts/episodes/{rec['ep']}/audio"
        return await self.book_file_path(rec["item"], n)

    async def book_file_path(self, item_id: str, n: int) -> str:
        files = (await self.manifest(item_id))["files"]
        if not 0 <= n < len(files):
            raise NotFound("track")
        return files[n]["url"]

    async def file_by_ino(self, item_id: str, ino: str) -> tuple[str, str]:
        """(bookdoe path, file name) of one audio file of an item on this user's shelf, by the `ino` the item lists
        (`audioFiles[].ino` is the bookdoe file id; a podcast episode's is the episode id). Only an exact match
        against the manifest bookdoe gives this account is served, so no path is ever built from the request."""
        if item_id.startswith("pod_"):
            show = await self.bd.get(f"{P}/podcasts/shows/{item_id[4:]}", ttl=5)
            if not any(e["id"] == ino for e in self.episodes_of(show)):
                raise NotFound("file")
            return f"{P}/podcasts/episodes/{ino}/audio", f"{ino}.mp3"
        m = await self.manifest(item_id)
        f = next((x for x in m["files"] if x["id"] == ino), None)
        if not f:
            raise NotFound("file")
        return f["url"], f"{ino}.{m.get('format') or 'mp3'}"


def client_time(value) -> float | None:
    """An Audiobookshelf client timestamp (`lastUpdate`, `updatedAt`: epoch milliseconds) in seconds; None when absent
    or not a number. A value small enough to be seconds already is taken as seconds."""
    try:
        t = float(value)
    except (TypeError, ValueError):
        return None
    if t != t or t <= 0 or t == float("inf"):
        return None
    return t / 1000.0 if t > 1e11 else t


def _filter_value(raw: str) -> str:
    """The client sends filter values as url-quoted base64 (`narrators.<b64>`); accept a plain value too."""
    text = unquote(raw)
    try:
        return base64.b64decode(text, validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        return text


def _seq(pos) -> float:
    try:
        return float(pos)
    except (TypeError, ValueError):
        return float("inf")


async def _wrap(fn, *a):
    return fn(*a)
