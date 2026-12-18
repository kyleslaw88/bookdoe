"""Whisper sync: keep the reading and listening positions of one work together, within a tolerance.

Both positions are stored per asset as ``percent`` (0..1 of the book). The ebook and the audiobook of a title are
different texts read at different speeds, so the match is approximate by design: it is as good as "how far through
the book" and is meant to land within a few percent. ``auto`` runs after every saved position (reader.set_progress)
and writes the same share of the book into the work's other format, so every client resumes from the last position
with no prompt. An ebook gets a percent and no location; its renderer places the percent itself.
"""
from __future__ import annotations

from typing import Any

from .. import db
from . import reader
from . import tracks as track_order

# Positions closer than this share of the book count as already in sync (0.02 = 2%).
TOLERANCE = 0.02
DEVICE_ID = "whispersync"


def _assets(work_id: str) -> dict[str, dict[str, Any]]:
    """One owned asset with a file per kind (the first), as {kind: asset}."""
    out: dict[str, dict[str, Any]] = {}
    for a in db.all("SELECT id,kind FROM media_assets WHERE work_id=? AND kind IN ('ebook','audiobook') AND status='owned' ORDER BY added_at,id", (work_id,)):
        if a["kind"] not in out and db.one("SELECT 1 FROM media_files WHERE asset_id=? AND missing=0", (a["id"],)):
            out[a["kind"]] = a
    return out


def audio_place(asset_id: str, percent: float) -> dict[str, Any] | None:
    """The track and offset in seconds that is `percent` of the way through the audiobook, or None without durations."""
    files = track_order.sort_files(db.all(
        "SELECT id,path,part_number,duration_seconds,embedded_json FROM media_files WHERE asset_id=? AND missing=0", (asset_id,)))
    durations = [float(f.get("duration_seconds") or 0) for f in files]
    total = sum(durations)
    if not files or total <= 0 or not all(d > 0 for d in durations):
        return None
    target = max(0.0, min(1.0, percent)) * total
    for f, d in zip(files, durations):
        if target < d:
            return {"file_id": f["id"], "position": target, "duration": total}
        target -= d
    return {"file_id": files[-1]["id"], "position": durations[-1], "duration": total}


def audio_percent(asset_id: str, file_id: str | None, position: float) -> float | None:
    """Overall share of the audiobook before `position` seconds into `file_id`; None if it cannot be worked out."""
    files = track_order.sort_files(db.all(
        "SELECT id,path,part_number,duration_seconds,embedded_json FROM media_files WHERE asset_id=? AND missing=0", (asset_id,)))
    total = sum(float(f.get("duration_seconds") or 0) for f in files)
    if total <= 0:
        return None
    before = 0.0
    for f in files:
        if f["id"] == file_id:
            return max(0.0, min(1.0, (before + max(0.0, position)) / total))
        before += float(f.get("duration_seconds") or 0)
    return None


def _state(asset: dict[str, Any], user_id: str) -> dict[str, Any] | None:
    p = reader.get_progress(asset["id"], user_id)
    if not p:
        return None
    pct = p["percent"]
    if pct is None and asset["kind"] == "audiobook":
        pct = audio_percent(asset["id"], p["file_id"], p["position"] or 0.0)
    if pct is None:
        return None
    return {"asset_id": asset["id"], "kind": asset["kind"], "percent": pct, "updated_at": p["updated_at"]}


def _target(follower: dict[str, Any], percent: float) -> dict[str, Any] | None:
    """What the follower's position should become."""
    if follower["kind"] == "audiobook":
        place = audio_place(follower["asset_id"], percent)
        if not place:
            return None
        return {"asset_id": follower["asset_id"], "kind": "audiobook", "percent": percent, **place}
    # An ebook renderer turns a share of the book into its own location (CFI or page); the server has no text index.
    return {"asset_id": follower["asset_id"], "kind": "ebook", "percent": percent, "location": None}


def auto(work_id: str, asset_id: str, user_id: str, *, file_id: str | None, position: float | None,
         percent: float | None, written_at: float, seek: bool = False) -> bool:
    """Called after a position is saved: write the equivalent last position for the other format of the work.

    ``written_at`` is when the saved position was made (the device's own clock when it sent one). Nothing is written
    when the work has no owned file of the other format, the two already agree within ``TOLERANCE``, the audiobook has no
    durations, or the other side holds a position made after ``written_at``. Returns whether a position was written.
    """
    assets = _assets(work_id)
    src = next((a for a in assets.values() if a["id"] == asset_id), None)
    if not src or len(assets) != 2:
        return False
    other = assets["audiobook" if src["kind"] == "ebook" else "ebook"]
    pct = percent
    if pct is None and src["kind"] == "audiobook":
        pct = audio_percent(asset_id, file_id, position or 0.0)
    if pct is None:
        return False
    theirs = _state(other, user_id)
    if theirs:
        row = reader.get_progress(other["id"], user_id)
        made = row.get("client_updated_at") or row["updated_at"]
        if made > written_at or abs(theirs["percent"] - pct) <= TOLERANCE:
            return False
        # #948: an audiobook's periodic or start-of-playback report (not an explicit scrub) must never pull the
        # ebook backwards: the app reports ~0 when it opens the book, which wiped the reading position.
        if src["kind"] == "audiobook" and not seek and pct < theirs["percent"] - TOLERANCE:
            return False
    t = _target({"asset_id": other["id"], "kind": other["kind"]}, pct)
    if not t:
        return False
    res = reader.set_progress(work_id, other["id"], user_id, file_id=t.get("file_id"), position=t.get("position"),
                              location=None, percent=pct, device_id=DEVICE_ID, duration=t.get("duration"), seek=True)
    return bool(res.get("applied"))
