"""Audiobookshelf compatibility API: libraries and library items (issue #212).

Third-party audiobook players that speak the Audiobookshelf (ABS) server API (Plappa, the official ABS app,
ShelfPlayer; docs/COMPAT_PLAYERS.md) browse with `GET /api/libraries`, `GET /api/libraries/:id/items`,
`GET /api/items/:id?expanded=1` and `GET /api/items/:id/cover`. This module answers those from bookdoe's own
Work / Edition / MediaAsset model; it never writes. The mapping rules are in docs/COMPAT_ABS.md:

* One audiobook library (`LIBRARY_ID`, a fixed id) holds every owned audiobook MediaAsset the caller may see.
  Ebook-only works are not in it: only `kind='audiobook'` assets are listed.
* One audiobook MediaAsset is one item, and the item id IS the asset id, so ids survive restarts, rescans and
  work merges (nothing is derived from row order or process state).
* A multipart audiobook (several media files on one asset) is one item whose tracks are the files in playing
  order (services.tracks.sort_files), each with its start offset in the whole book.
* A converted copy (derived asset) is hidden, unless the work offers derived copies to legacy clients; then
  the copy is listed in place of its source, as the Player API does for a client that declares no formats.

Off by default: main.py mounts this router only when `BOOKDOE_COMPAT_ABS` is on. Authentication is the normal
bookdoe identity (session or API key; issue #211 adds the ABS login and compat tokens) and every answer applies
the same kids visibility as the Player API. Filesystem paths are never sent: ABS clients get file names only.
"""
from __future__ import annotations

import base64
import binascii
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from . import auth, db
from .services import covers, devices, reader, tagging
from .services import tracks as track_order

router = APIRouter(prefix="/api", tags=["compat-abs"])

# A fixed, UUID-shaped id: some ABS clients decode library ids as UUIDs, and it must never change.
LIBRARY_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "bookdoe:compat-abs:library:audiobooks"))
LIBRARY_NAME = "Audiobooks"
FOLDER_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "bookdoe:compat-abs:folder:audiobooks"))

AUDIO_MIME = {".m4b": "audio/mp4", ".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".flac": "audio/flac", ".ogg": "audio/ogg",
              ".opus": "audio/ogg", ".wav": "audio/wav", ".aac": "audio/aac"}

# ABS sort keys -> the key of the row built by _rows(). Unknown keys fall back to the title.
SORT_KEYS = {
    "media.metadata.title": "sort_title", "media.metadata.authorName": "author_name",
    "media.metadata.authorNameLF": "author_name_lf", "media.metadata.narratorName": "narrator_name",
    "media.metadata.seriesName": "series_name", "media.metadata.publishedYear": "published_year",
    "addedAt": "added_at", "birthtimeMs": "added_at", "updatedAt": "updated_at", "mtimeMs": "updated_at",
    "media.duration": "duration", "size": "size",
}
FILTER_GROUPS = {"authors", "narrators", "series", "genres", "tags", "languages"}


def _ms(ts: float | None) -> int | None:
    return int(ts * 1000) if ts is not None else None


def _year(*dates: str | None) -> str | None:
    for d in dates:
        m = re.match(r"\s*(\d{4})", d or "")
        if m:
            return m.group(1)
    return None


def _library() -> dict[str, Any]:
    return {"id": LIBRARY_ID, "name": LIBRARY_NAME, "displayOrder": 1, "icon": "audiobookshelf", "mediaType": "book",
            "provider": "audible",
            "folders": [{"id": FOLDER_ID, "fullPath": "/audiobooks", "libraryId": LIBRARY_ID, "addedAt": 0}],
            "settings": {"coverAspectRatio": 1, "disableWatcher": True, "skipMatchingMediaWithAsin": True,
                         "skipMatchingMediaWithIsbn": True, "autoScanCronExpression": None, "audiobooksOnly": True,
                         "hideSingleBookSeries": False, "onlyShowLaterBooksInContinueSeries": False,
                         "metadataPrecedence": [], "podcastSearchRegion": "us"},
            "createdAt": 0, "lastUpdate": 0, "lastScan": None, "lastScanVersion": None}


def _library_or_404(library_id: str) -> None:
    if library_id != LIBRARY_ID:
        raise HTTPException(404, "Library not found")


def _in(col: str, values: list[str]) -> tuple[str, tuple[str, ...]]:
    return f"{col} IN ({','.join('?' * len(values))})", tuple(values)


def _playable(path: str) -> bool:
    return Path(path).suffix.lower() in reader.PLAYABLE_AUDIO_EXTS


def _rows(user: dict[str, Any], asset_id: str | None = None) -> list[dict[str, Any]]:
    """Every item the user may see (or just `asset_id`), as flat rows with everything the list needs to filter and
    sort: a constant number of queries whatever the library size."""
    visible, vparams = tagging.kids_visibility(user)
    where, params = [visible, "a.kind='audiobook'", "a.status='owned'"], list(vparams)
    if asset_id is not None:
        where.append("a.id=?"); params.append(asset_id)
    assets = db.all(
        "SELECT a.id,a.work_id,a.edition_id,a.format,a.narrator_json,a.duration_seconds a_duration,a.abridged,"
        "a.added_at,a.updated_at a_updated,a.derived_from_asset_id,w.title,w.sort_title,w.subtitle,w.description,"
        "w.first_publish_date,w.primary_language,w.updated_at w_updated,w.offer_derived_to_legacy_clients offer_derived,"
        "e.publisher,e.release_date,e.language e_language,e.duration_seconds e_duration "
        "FROM media_assets a JOIN works w ON w.id=a.work_id LEFT JOIN editions e ON e.id=a.edition_id "
        f"WHERE {' AND '.join(where)}", tuple(params))  # nosec B608
    if not assets:
        return []
    files: dict[str, list[dict[str, Any]]] = {}
    fw, fp = _in("asset_id", [a["id"] for a in assets])
    for f in db.all(f"SELECT id,asset_id,path,part_number,size_bytes,duration_seconds,embedded_json FROM media_files "
                    f"WHERE {fw} AND missing=0", fp):  # nosec B608
        if _playable(f["path"]):
            files.setdefault(f["asset_id"], []).append(f)
    assets = [a for a in assets if files.get(a["id"])]
    # Derived copies: hidden, or (work flag set) shown in place of their source.
    shown_derived = {a["derived_from_asset_id"] for a in assets if a["derived_from_asset_id"] and a["offer_derived"]}
    assets = [a for a in assets if (a["offer_derived"] if a["derived_from_asset_id"] else a["id"] not in shown_derived)]
    if not assets:
        return []
    work_ids = sorted({a["work_id"] for a in assets})
    ww, wp = _in("wc.work_id", work_ids)
    people: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for r in db.all(f"SELECT wc.work_id,wc.role,c.id,c.name,c.sort_name FROM work_contributors wc "
                    f"JOIN contributors c ON c.id=wc.contributor_id WHERE {ww} AND wc.role IN ('author','narrator') "
                    "ORDER BY wc.ord,c.name", wp):  # nosec B608
        people.setdefault(r["work_id"], {}).setdefault(r["role"], []).append(r)
    sw, sp = _in("sm.work_id", work_ids)
    series: dict[str, list[dict[str, Any]]] = {}
    for r in db.all(f"SELECT sm.work_id,s.id,s.name,sm.position FROM series_memberships sm JOIN series s ON s.id=sm.series_id "
                    f"WHERE {sw} ORDER BY s.name", sp):  # nosec B608
        series.setdefault(r["work_id"], []).append({"id": r["id"], "name": r["name"], "sequence": r["position"]})
    gw, gp = _in("work_id", work_ids)
    genres: dict[str, list[str]] = {}
    for r in db.all(f"SELECT DISTINCT work_id,value FROM work_audience_signals WHERE {gw} AND kind='category' "
                    "ORDER BY value", gp):  # nosec B608
        genres.setdefault(r["work_id"], []).append(r["value"])
    tw, tp = _in("wt.work_id", work_ids)
    tags: dict[str, list[str]] = {}
    for r in db.all(f"SELECT wt.work_id,t.name FROM work_tags wt JOIN tags t ON t.id=wt.tag_id "
                    f"WHERE {tw} AND t.kind='manual' ORDER BY t.name", tp):  # nosec B608
        tags.setdefault(r["work_id"], []).append(r["name"])

    out = []
    for a in assets:
        fs = track_order.sort_files(files[a["id"]])
        authors = [{"id": p["id"], "name": p["name"]} for p in people.get(a["work_id"], {}).get("author", [])]
        authors_lf = [p["sort_name"] or p["name"] for p in people.get(a["work_id"], {}).get("author", [])]
        narrators = [str(n) for n in db.json_load(a["narrator_json"], []) or [] if n] or \
            [p["name"] for p in people.get(a["work_id"], {}).get("narrator", [])]
        ser = series.get(a["work_id"], [])
        g = genres.get(a["work_id"]) or _embedded_genres(fs)
        file_seconds = sum(float(f["duration_seconds"] or 0) for f in fs)
        out.append({
            "id": a["id"], "work_id": a["work_id"], "asset": a, "files": fs,
            "title": a["title"], "sort_title": (a["sort_title"] or a["title"] or "").casefold(),
            "authors": authors, "author_name": ", ".join(x["name"] for x in authors).casefold(),
            "author_name_lf": ", ".join(authors_lf).casefold(), "narrators": narrators,
            "narrator_name": ", ".join(narrators).casefold(), "series": ser,
            "series_name": ", ".join(s["name"] for s in ser).casefold(), "genres": g, "tags": tags.get(a["work_id"], []),
            "language": a["e_language"] or a["primary_language"],
            "published_year": _year(a["release_date"], a["first_publish_date"]),
            "duration": file_seconds or float(a["a_duration"] or a["e_duration"] or 0),
            "size": sum(int(f["size_bytes"] or 0) for f in fs),
            "added_at": a["added_at"], "updated_at": max(a["a_updated"] or 0, a["w_updated"] or 0),
        })
    return out


def _embedded_genres(files: list[dict[str, Any]]) -> list[str]:
    """The `genre` tag of the first file, when bookdoe holds no categories for the work."""
    data = db.json_load(files[0].get("embedded_json"), {}) or {}
    raw = (data.get("embedded_tags") or {}).get("genre") or data.get("genre")
    return [g.strip() for g in re.split(r"[;/]", str(raw)) if g.strip()] if raw else []


def _decode_filter(raw: str) -> tuple[str, str]:
    """ABS sends `filter=<group>.<base64 value>`; 400 on anything else."""
    group, _, value = raw.partition(".")
    if group not in FILTER_GROUPS or not value:
        raise HTTPException(400, f"Unsupported filter: {group}")
    try:
        text = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_" if "-" in value or "_" in value else None,
                                validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise HTTPException(400, "Filter value is not base64")
    return group, text


def _matches(row: dict[str, Any], group: str, value: str) -> bool:
    if group == "authors":
        return any(a["id"] == value for a in row["authors"])
    if group == "series":
        return not row["series"] if value == "no-series" else any(s["id"] == value for s in row["series"])
    if group == "narrators":
        return value in row["narrators"]
    if group == "genres":
        return value in row["genres"]
    if group == "tags":
        return value in row["tags"]
    return (row["language"] or "") == value


def _sort_value(row: dict[str, Any], key: str) -> tuple[Any, ...]:
    v = row[key]
    return (v is None, v if v is not None else 0)


def _metadata(row: dict[str, Any], expanded: bool) -> dict[str, Any]:
    a = row["asset"]
    m = {"title": row["title"], "titleIgnorePrefix": row["title"], "subtitle": a["subtitle"],
         "authors": row["authors"], "narrators": row["narrators"], "series": row["series"], "genres": row["genres"],
         "publishedYear": row["published_year"], "publishedDate": a["release_date"] or a["first_publish_date"],
         "publisher": a["publisher"], "description": a["description"], "isbn": None, "asin": None,
         "language": row["language"], "explicit": False, "abridged": bool(a["abridged"])}
    names = {"authorName": ", ".join(x["name"] for x in row["authors"]), "narratorName": ", ".join(row["narrators"]),
             "seriesName": ", ".join(f"{s['name']} #{s['sequence']}" if s["sequence"] else s["name"] for s in row["series"])}
    if expanded:
        m |= names | {"authorNameLF": names["authorName"]}
    return m


def _file_name(row: dict[str, Any], i: int) -> str:
    """A display file name; the real path (folder and root names) is never sent."""
    ext = Path(row["files"][i]["path"]).suffix.lower()
    return f"{row['title']}{ext}" if len(row["files"]) == 1 else f"{row['title']} - Part {i + 1}{ext}"


def _audio(row: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """(audioFiles, tracks, chapters). Tracks are the files in playing order with their offset in the book; the
    content URL is the ABS file route (`/api/items/:id/file/:ino`, served by the streaming routes, #213). Chapters:
    the embedded markers of a single file, else one chapter per track (as ABS builds them for a multi-file book)."""
    t = _ms(row["added_at"])
    afiles, tracks, offset = [], [], 0.0
    for i, f in enumerate(row["files"]):
        ext = Path(f["path"]).suffix.lower()
        name = _file_name(row, i)
        dur = float(f["duration_seconds"] or 0)
        meta = {"filename": name, "ext": ext, "path": f"/{row['id']}/{f['id']}{ext}", "relPath": name,
                "size": int(f["size_bytes"] or 0), "mtimeMs": t, "ctimeMs": t, "birthtimeMs": t}
        title = Path(name).stem
        afiles.append({"index": i + 1, "ino": f["id"], "metadata": meta, "addedAt": t, "updatedAt": t,
                       "trackNumFromMeta": track_order.track_number(f.get("embedded_json")),
                       "trackNumFromFilename": None, "discNumFromMeta": None, "discNumFromFilename": None,
                       "manuallyVerified": False, "invalid": False, "exclude": False, "error": None,
                       "format": ext.lstrip("."), "duration": dur, "bitRate": None, "language": None, "codec": None,
                       "timeBase": None, "channels": None, "channelLayout": None, "chapters": [], "embeddedCoverArt": None,
                       "metaTags": {}, "mimeType": AUDIO_MIME.get(ext, "application/octet-stream")})
        tracks.append({"index": i + 1, "startOffset": offset, "duration": dur, "title": title,
                       "contentUrl": f"/api/items/{row['id']}/file/{f['id']}",
                       "mimeType": AUDIO_MIME.get(ext, "application/octet-stream"), "codec": None, "metadata": meta})
        offset += dur
    chapters: list[dict[str, Any]] = []
    if len(row["files"]) == 1:
        safe = devices.resolve_library_file(row["files"][0]["path"])
        chapters = [{"id": i, "start": c["start"], "end": c["end"], "title": c["title"]}
                    for i, c in enumerate(reader.chapters_for_file(safe) if safe else [])]
    if not chapters:
        chapters = [{"id": i, "start": tr["startOffset"], "end": tr["startOffset"] + tr["duration"], "title": tr["title"]}
                    for i, tr in enumerate(tracks)]
    return afiles, tracks, chapters


def _item(row: dict[str, Any], *, minified: bool = False, expanded: bool = False) -> dict[str, Any]:
    t_add, t_upd = _ms(row["added_at"]), _ms(row["updated_at"])
    cover = f"/api/items/{row['id']}/cover" if covers.has_cached(row["work_id"]) else None
    n = len(row["files"])
    item = {"id": row["id"], "ino": row["id"], "oldLibraryItemId": None, "libraryId": LIBRARY_ID, "folderId": FOLDER_ID,
            "path": f"/{row['id']}", "relPath": row["id"], "isFile": n == 1, "mtimeMs": t_upd, "ctimeMs": t_upd,
            "birthtimeMs": t_add, "addedAt": t_add, "updatedAt": t_upd, "lastScan": None, "scanVersion": None,
            "isMissing": False, "isInvalid": False, "mediaType": "book"}
    media = {"id": row["id"], "libraryItemId": row["id"], "coverPath": cover, "tags": row["tags"], "ebookFile": None}
    if minified:
        media |= {"metadata": _metadata(row, expanded=True), "numTracks": n, "numAudioFiles": n,
                  "numMissingParts": 0, "numInvalidAudioFiles": 0, "duration": row["duration"], "size": row["size"],
                  "ebookFormat": None}
        return item | {"numFiles": n, "size": row["size"], "media": media}
    afiles, tracks, chapters = _audio(row)
    media |= {"metadata": _metadata(row, expanded=expanded), "audioFiles": afiles, "chapters": chapters, "missingParts": []}
    item["libraryFiles"] = [{"ino": af["ino"], "metadata": af["metadata"], "addedAt": af["addedAt"],
                             "updatedAt": af["updatedAt"], "isSupplementary": False, "fileType": "audio"} for af in afiles]
    if expanded:
        media |= {"duration": sum(tr["duration"] for tr in tracks) or row["duration"], "size": row["size"], "tracks": tracks}
        item["size"] = row["size"]
    return item | {"media": media}


def _one(item_id: str, user: dict[str, Any]) -> dict[str, Any]:
    rows = _rows(user, item_id)
    if not rows:
        raise HTTPException(404, "Item not found")
    return rows[0]


@router.get("/libraries")
def libraries(user=Depends(auth.require_user)):
    return {"libraries": [_library()]}


@router.get("/libraries/{library_id}")
def library(library_id: str, user=Depends(auth.require_user)):
    _library_or_404(library_id)
    return _library()


@router.get("/libraries/{library_id}/items")
def library_items(library_id: str, limit: int = Query(0, ge=0, le=10000), page: int = Query(0, ge=0),
                  sort: str | None = Query(None, max_length=80), desc: int = Query(0, ge=0, le=1),
                  filter: str | None = Query(None, max_length=1000), minified: int = Query(0, ge=0, le=1),
                  collapseseries: int = Query(0, ge=0, le=1), include: str | None = Query(None, max_length=200),
                  user=Depends(auth.require_user)):
    """ABS paging (`limit`, 0 = all, and a 0-based `page`), sorting (`sort` an ABS key, `desc=1`) and filtering
    (`filter=<authors|narrators|series|genres|tags|languages>.<base64 value>`). `collapseseries` is accepted and
    ignored: every item is listed on its own."""
    _library_or_404(library_id)
    rows = _rows(user)
    if filter:
        group, value = _decode_filter(filter)
        rows = [r for r in rows if _matches(r, group, value)]
    key = SORT_KEYS.get(sort or "", "sort_title")
    rows.sort(key=lambda r: r["id"])                      # a stable tie-break, so pages never overlap
    rows.sort(key=lambda r: _sort_value(r, key), reverse=bool(desc))
    if desc:                                               # missing values last in both directions
        rows.sort(key=lambda r: r[key] is None)
    total = len(rows)
    chunk = rows[page * limit:(page + 1) * limit] if limit else rows
    return {"results": [_item(r, minified=bool(minified), expanded=False) for r in chunk], "total": total,
            "limit": limit, "page": page, "sortBy": sort, "sortDesc": bool(desc), "filterBy": filter,
            "mediaType": "book", "minified": bool(minified), "collapseseries": bool(collapseseries),
            "include": include or "", "offset": page * limit}


@router.get("/items/{item_id}")
def item(item_id: str, expanded: int = Query(0, ge=0, le=1), include: str | None = Query(None, max_length=200),
         user=Depends(auth.require_user)):
    """One item; `expanded=1` adds tracks, duration, size and the joined name fields, as ABS does."""
    return _item(_one(item_id, user), expanded=bool(expanded))


@router.get("/items/{item_id}/cover")
def item_cover(item_id: str, width: int | None = Query(None, ge=1, le=4096), height: int | None = Query(None, ge=1, le=4096),
               format: str | None = Query(None, max_length=10), raw: int | None = None, user=Depends(auth.require_user)):
    """The work's cover from bookdoe's cover cache; `width`/`height` pick a scaled copy (longest side), when
    ffmpeg can make one. `format` is accepted and ignored: the cached image's own type is served."""
    row = _one(item_id, user)
    hit = covers.cached(row["work_id"])
    if not hit:
        raise HTTPException(404, "No cover available")
    path = hit["path"]
    size = max(width or 0, height or 0)
    if size and not raw:
        path = covers.thumbnail(row["work_id"], hit["path"], min(size, 1024)) or hit["path"]
    return FileResponse(path, media_type=hit.get("content_type") or "image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})
