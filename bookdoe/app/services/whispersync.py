"""Whisper sync: keep the reading and listening positions of one work together, within a tolerance.

Both positions are stored per asset as ``percent`` (0..1 of the book). The ebook and the audiobook of a title are
different texts read at different speeds, so the match is approximate by design: it is as good as "how far through
the book" and is meant to land within a few percent. ``plan`` compares them and names the one that moved last as
the leader; ``apply`` writes the leader's place into the other asset. Nothing here moves a position by itself.
"""
from __future__ import annotations

from typing import Any

from .. import db
from . import reader
from . import tracks as track_order

# Positions closer than this share of the book count as already in sync (0.02 = 2%).
TOLERANCE = 0.02
DEVICE_ID = "whispersync"


class WhisperSyncError(ValueError):
    """The work has nothing to sync, or the target cannot be placed."""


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


def plan(work_id: str, user_id: str) -> dict[str, Any]:
    """Where each side is, which one leads, and whether they already agree within the tolerance."""
    assets = _assets(work_id)
    states = {k: _state(a, user_id) for k, a in assets.items()}
    out: dict[str, Any] = {"work_id": work_id, "tolerance": TOLERANCE, "available": len(assets) == 2,
                           "ebook": states.get("ebook"), "audiobook": states.get("audiobook"),
                           "in_sync": None, "leader": None, "target": None}
    e, a = states.get("ebook"), states.get("audiobook")
    if not (e and a):
        return out
    out["in_sync"] = abs(e["percent"] - a["percent"]) <= TOLERANCE
    leader, follower = (e, a) if e["updated_at"] >= a["updated_at"] else (a, e)
    out["leader"] = leader["kind"]
    if not out["in_sync"]:
        out["target"] = _target(follower, leader["percent"])
    return out


def _target(follower: dict[str, Any], percent: float) -> dict[str, Any] | None:
    """What the follower's position should become."""
    if follower["kind"] == "audiobook":
        place = audio_place(follower["asset_id"], percent)
        if not place:
            return None
        return {"asset_id": follower["asset_id"], "kind": "audiobook", "percent": percent, **place}
    # An ebook renderer turns a share of the book into its own location (CFI or page); the server has no text index.
    return {"asset_id": follower["asset_id"], "kind": "ebook", "percent": percent, "location": None}


def apply(work_id: str, user_id: str, *, device_id: str | None = None) -> dict[str, Any]:
    """Move the trailing side to the leading side's place. Returns the plan taken (``applied`` says whether it moved)."""
    p = plan(work_id, user_id)
    if not p["available"]:
        raise WhisperSyncError("Whisper sync needs both an ebook and an audiobook of this title")
    if p["leader"] is None:
        raise WhisperSyncError("Read or listen to one of them first")
    if p["in_sync"]:
        p["applied"] = False
        return p
    t = p["target"]
    if not t:
        raise WhisperSyncError("The audiobook has no durations to place a position in")
    reader.set_progress(work_id, t["asset_id"], user_id, file_id=t.get("file_id"), position=t.get("position"),
                        location=None, percent=t["percent"], device_id=device_id or DEVICE_ID,
                        duration=t.get("duration"), seek=True)
    p["applied"] = True
    return p
