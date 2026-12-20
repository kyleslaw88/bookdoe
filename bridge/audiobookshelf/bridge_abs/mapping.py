"""Builders for the Audiobookshelf objects Music Assistant's provider parses (aioaudiobookshelf
0.1.25 .. 0.2.x). Always the full superset of required keys: extra keys are ignored by the client,
and across those versions only relaxations happened, so sending everything is the robust choice.
Pure functions: no I/O."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime

START_MS = int(time.time() * 1000)
LIB_BOOKS, LIB_PODS = "lib-books", "lib-podcasts"
SERVER_VERSION = "2.30.0"

SERVER_SETTINGS = {
    "id": "server-settings", "scannerFindCovers": False, "scannerCoverProvider": "none", "scannerParseSubtitle": False,
    "scannerPreferMatchedMetadata": False, "scannerDisableWatcher": True, "storeCoverWithItem": False,
    "storeMetadataWithItem": False, "metadataFileFormat": "json", "rateLimitLoginRequests": 10,
    "rateLimitLoginWindow": 600000, "backupSchedule": "", "backupsToKeep": 0, "maxBackupSize": 0,
    "loggerDailyLogsToKeep": 0, "loggerScannerLogsToKeep": 0, "homeBookshelfView": 0, "bookshelfView": 0,
    "sortingIgnorePrefix": False, "sortingPrefixes": [], "chromecastEnabled": False, "dateFormat": "MM/dd/yyyy",
    "timeFormat": "HH:mm", "language": "en-us", "logLevel": 2, "version": SERVER_VERSION}


def ms(ts: float | None) -> int:
    return int((time.time() if ts is None else ts) * 1000)


def split_book(item_id: str) -> tuple[str, str]:
    work, _, asset = item_id.partition("_")
    return work, asset


def pod_id(show_id: str) -> str:
    return "pod_" + show_id


def fmeta(name: str, ext: str) -> dict:
    return {"filename": name, "ext": ext, "path": f"/{name}", "relPath": name, "ctimeMs": START_MS}


def item_base(item_id: str, lib: str, updated: float | None) -> dict:
    return {"id": item_id, "ino": item_id, "libraryId": lib, "folderId": "fold-" + lib, "path": "/" + item_id,
            "relPath": item_id, "isFile": False, "mtimeMs": ms(updated), "ctimeMs": ms(updated),
            "birthtimeMs": ms(updated), "addedAt": ms(updated), "updatedAt": ms(updated),
            "isMissing": False, "isInvalid": False}


def library_obj(lid: str, name: str, mtype: str, order: int) -> dict:
    return {"id": lid, "name": name, "folders": [{"id": "fold-" + lid, "fullPath": "/" + lid, "libraryId": lid,
                                                  "addedAt": START_MS}],
            "displayOrder": order, "icon": "audiobookshelf" if mtype == "book" else "podcast", "mediaType": mtype,
            "provider": "audible", "settings": {}, "createdAt": START_MS, "lastUpdate": START_MS}


def libraries() -> list[dict]:
    return [library_obj(LIB_BOOKS, "bookdoe Audiobooks", "book", 1), library_obj(LIB_PODS, "bookdoe Podcasts", "podcast", 2)]


def book_meta(w: dict, minified: bool) -> dict:
    authors = w.get("authors") or []
    narr = [n["name"] for n in w.get("narrators") or []]
    series = w.get("series") or []
    m = {"title": w["title"], "subtitle": w.get("subtitle"), "genres": [], "publishedYear": w.get("year"),
         "publisher": None, "description": w.get("description"), "language": w.get("language"), "explicit": False,
         "titleIgnorePrefix": w.get("sort_title") or w["title"],
         "authorName": ", ".join(a["name"] for a in authors), "authorNameLF": ", ".join(a["name"] for a in authors),
         "narratorName": ", ".join(narr), "seriesName": ", ".join(s["name"] for s in series)}
    if not minified:
        m |= {"authors": [{"id": a["id"], "name": a["name"]} for a in authors], "narrators": narr,
              "series": [{"id": s["id"], "name": s["name"], "sequence": s.get("position")} for s in series]}
    return m


MIME = {"m4b": "audio/mp4", "m4a": "audio/mp4", "mp4": "audio/mp4", "mp3": "audio/mpeg", "aac": "audio/aac",
        "flac": "audio/flac", "ogg": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav"}


def mime_of(fmt: str | None) -> str:
    return MIME.get((fmt or "mp3").lower(), "application/octet-stream")


def track_list(files: list[dict], durations: list[float | None], fmt: str | None,
               url_for: Callable[[int], str]) -> tuple[list[dict], list[dict], float]:
    """(tracks, audioFiles, total). With any unknown duration in a multi-file book the offsets after it
    are wrong, so callers treat such a book as unmappable (see Account.mappable)."""
    ext, mime = "." + (fmt or "mp3"), mime_of(fmt)
    tracks, afiles, off = [], [], 0.0
    for i, (f, d) in enumerate(zip(files, durations, strict=True)):
        name = f"{f['id']}{ext}"
        tracks.append({"index": i + 1, "startOffset": off, "duration": d, "title": f.get("title") or name,
                       "contentUrl": url_for(i), "metadata": fmeta(name, ext), "mimeType": mime})
        afiles.append({"index": i + 1, "ino": f["id"], "metadata": fmeta(name, ext), "addedAt": START_MS,
                       "updatedAt": START_MS, "manuallyVerified": False, "exclude": False, "format": ext[1:],
                       "duration": d, "codec": ext[1:], "timeBase": "1/44100", "mimeType": mime})
        off += d or 0.0
    return tracks, afiles, off


def chapters_of(m: dict, tracks: list[dict] | None = None) -> list[dict]:
    """bookdoe's chapters (the file's tags, else the ones stored at scan time). A multi-file book without them
    gets one chapter per track, as Audiobookshelf does, once every track's duration is known."""
    out = []
    for i, c in enumerate(m.get("chapters") or []):
        try:
            start = float(c["start"])
            out.append({"id": c.get("index", i), "start": start, "end": float(c.get("end") or start),
                        "title": c.get("title") or f"Chapter {i + 1}"})
        except (KeyError, TypeError, ValueError):
            continue
    if not out and tracks and len(tracks) > 1 and all(t["duration"] is not None for t in tracks):
        out = [{"id": i, "start": t["startOffset"], "end": t["startOffset"] + t["duration"], "title": t["title"]}
               for i, t in enumerate(tracks)]
    return out


def book_expanded(w: dict, asset: dict, updated: float | None, tracks: list[dict], afiles: list[dict],
                  total: float, chapters: list[dict]) -> dict:
    item_id = f"{w['id']}_{asset['id']}"
    d = item_base(item_id, LIB_BOOKS, updated)
    d |= {"mediaType": "book", "libraryFiles": [], "size": asset.get("size_bytes") or 0,
          "media": {"libraryItemId": item_id, "metadata": book_meta(w, minified=False), "audioFiles": afiles,
                    "chapters": chapters, "duration": total, "size": asset.get("size_bytes") or 0, "tracks": tracks,
                    "tags": [], "coverPath": "/cover" if w.get("has_cover") else None}}
    return d


def book_minified(w: dict, asset: dict, updated: float | None, duration: float) -> dict:
    item_id = f"{w['id']}_{asset['id']}"
    n = asset.get("file_count") or 1
    d = item_base(item_id, LIB_BOOKS, updated)
    d |= {"mediaType": "book", "numFiles": n, "size": asset.get("size_bytes") or 0,
          "media": {"metadata": book_meta(w, minified=True), "numTracks": n, "numAudioFiles": n, "numChapters": 0,
                    "duration": float(duration), "size": asset.get("size_bytes") or 0, "tags": [],
                    "coverPath": "/cover" if w.get("has_cover") else None}}
    return d


def episode_expanded(show: dict, e: dict, season: dict | None, content_url: str) -> dict:
    pid = pod_id(show["id"])
    pub = None
    if e.get("release_date"):
        try:
            pub = int(datetime.fromisoformat(e["release_date"]).replace(tzinfo=UTC).timestamp() * 1000)
        except ValueError:
            pub = None
    name = f"{e['id']}.mp3"
    dur = e.get("duration_seconds")
    return {"libraryItemId": pid, "id": e["id"], "season": str((season or {}).get("number", "")), "episode": "",
            "episodeType": "full", "title": e["title"], "subtitle": "", "description": e.get("description") or "",
            "pubDate": e.get("release_date") or "", "publishedAt": pub, "addedAt": pub or START_MS,
            "updatedAt": pub or START_MS, "duration": float(dur or 0.0), "size": 0,
            "audioTrack": {"index": 1, "startOffset": 0.0, "duration": dur, "title": e["title"],
                           "contentUrl": content_url, "metadata": fmeta(name, ".mp3"), "mimeType": "audio/mpeg"}}


def podcast_media_base(show: dict) -> dict:
    return {"coverPath": "/cover" if show.get("cover_url") else None, "autoDownloadEpisodes": False,
            "autoDownloadSchedule": "0 * * * *", "maxEpisodesToKeep": 0, "maxNewEpisodesToDownload": 0,
            "metadata": {"title": show["title"], "author": None, "description": None, "genres": [], "explicit": False,
                         "titleIgnorePrefix": show["title"]}, "size": 0}


def podcast_expanded(show: dict, episodes: list[dict]) -> dict:
    d = item_base(pod_id(show["id"]), LIB_PODS, None)
    d |= {"mediaType": "podcast", "libraryFiles": [], "size": 0,
          "media": podcast_media_base(show) | {"libraryItemId": pod_id(show["id"]), "tags": [], "episodes": episodes}}
    return d


def podcast_minified(show: dict, n_episodes: int) -> dict:
    d = item_base(pod_id(show["id"]), LIB_PODS, None)
    d |= {"mediaType": "podcast", "numFiles": n_episodes, "size": 0,
          "media": podcast_media_base(show) | {"numEpisodes": n_episodes}}
    return d


def progress_obj(pid: str, item: str, ep: str | None, cur: float, dur: float | None, finished: bool,
                 updated: float | None) -> dict:
    return {"id": pid, "libraryItemId": item, "episodeId": ep, "duration": dur, "currentTime": cur,
            "progress": (cur / dur) if dur else (1.0 if finished else None), "isFinished": finished,
            "hideFromContinueListening": False, "lastUpdate": ms(updated), "startedAt": ms(updated),
            "finishedAt": ms(updated) if finished else None}


def user_obj(user_id: str, username: str, progress: list[dict], token: str | None = None) -> dict:
    return {"id": user_id, "username": username, "type": "user", "token": token, "mediaProgress": progress,
            "seriesHideFromContinueListening": [], "bookmarks": [], "isActive": True, "isLocked": False,
            "createdAt": START_MS, "permissions": {"download": True, "update": False, "delete": False, "upload": False,
                                                   "accessAllLibraries": True, "accessAllTags": True,
                                                   "accessExplicitContent": True},
            "librariesAccessible": [], "itemTagsAccessible": []}


def login_response(user: dict) -> dict:
    return {"user": user, "userDefaultLibraryId": LIB_BOOKS, "serverSettings": SERVER_SETTINGS, "Source": "local"}


def page(request_limit: int, request_page: int, results: list) -> dict:
    lim = request_limit if request_limit > 0 else len(results) or 1
    return {"total": len(results), "limit": request_limit, "page": request_page,
            "results": results[request_page * lim:(request_page + 1) * lim]}


def author_obj(a: dict, num_books: int | None = None) -> dict:
    d = {"id": a["id"], "name": a["name"], "asin": None, "description": None, "imagePath": None,
         "addedAt": START_MS, "updatedAt": START_MS}
    if num_books is not None:
        d["numBooks"] = num_books
    return d


def session_obj(sid: str, user_id: str, item: str, ep: str | None, mtype: str, duration: float, title: str,
                author: str, tracks: list[dict], start: float, device: dict, player: str, chapters: list[dict],
                started: float | None = None) -> dict:
    now = datetime.now(UTC)
    t = started or time.time()
    return {"id": sid, "userId": user_id, "libraryId": LIB_PODS if ep else LIB_BOOKS, "libraryItemId": item,
            "episodeId": ep, "mediaType": mtype, "mediaMetadata": {"title": title, "genres": [], "explicit": False},
            "displayTitle": title, "displayAuthor": author, "coverPath": "/cover", "duration": duration,
            "playMethod": 0, "mediaPlayer": player, "deviceInfo": device, "serverVersion": SERVER_VERSION,
            "date": now.strftime("%Y-%m-%d"), "dayOfWeek": now.strftime("%A"), "timeListening": 0,
            "startTime": start, "currentTime": start, "startedAt": ms(t), "updatedAt": ms(time.time()),
            "chapters": chapters, "audioTracks": tracks}
