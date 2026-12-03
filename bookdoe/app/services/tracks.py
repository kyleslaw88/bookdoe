"""Chapter order of a multi-file audiobook from the embedded ``track`` tag (``n`` or ``n/N``)."""
from __future__ import annotations

import logging
import re
from typing import Any

from .. import db

log = logging.getLogger(__name__)


def track_number(embedded_json: Any) -> int | None:
    """The track number in a media file's stored tags, else None."""
    data = embedded_json if isinstance(embedded_json, dict) else db.json_load(embedded_json, {}) or {}
    tags = data.get("embedded_tags") or {}
    m = re.match(r"\s*(\d+)", str(tags.get("track") or data.get("track") or ""))
    return int(m.group(1)) if m else None


def _ranges(nums: list[int]) -> str:
    out: list[str] = []
    run = sorted(set(nums))
    start = prev = None
    for n in run + [None]:
        if start is None:
            start = prev = n
        elif n is not None and n == prev + 1:
            prev = n
        else:
            out.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = n
    return ", ".join(out)


def track_order_problem(tracks: list[int | None]) -> str | None:
    """Why the track tags cannot give the chapter order of these files, or None when they can: every file has a
    track number, the numbers are distinct and contiguous (max - min + 1 == N: no wrap, no gaps)."""
    if any(t is None for t in tracks):
        return "a file has no track tag"
    nums = [t for t in tracks if t is not None]
    if len(set(nums)) != len(nums):
        return "track tags not distinct"
    if nums and max(nums) - min(nums) + 1 != len(nums):
        return f"track tags not contiguous: {_ranges(nums)}"
    return None


def track_order_is_trustworthy(tracks: list[int | None]) -> bool:
    """True when the track tags can be used as the chapter order (see track_order_problem)."""
    return track_order_problem(tracks) is None


def part_numbers_from_tracks(files: list[dict[str, Any]]) -> dict[str, int]:
    """{file id: part number} for the files still without one, when there are several files and every file has a track tag
    with the numbers distinct and exactly 1..N, and any part number already set equals its track (files added to a
    partly numbered asset); else {} (leave the files as they are)."""
    if len(files) < 2:
        return {}
    tracks = [track_number(f.get("embedded_json")) for f in files]
    if not track_order_is_trustworthy(tracks) or sorted(tracks) != list(range(1, len(files) + 1)):
        return {}
    if any(f.get("part_number") is not None and f["part_number"] != t for f, t in zip(files, tracks)):
        return {}
    return {f["id"]: t for f, t in zip(files, tracks) if f.get("part_number") is None}


def assign_part_numbers(conn, asset_id: str) -> int:
    """Set part_number on the asset's files from the track tags (see part_numbers_from_tracks); returns files changed."""
    rows = [dict(r) for r in conn.execute(
        "SELECT id,part_number,embedded_json FROM media_files WHERE asset_id=? AND missing=0", (asset_id,)).fetchall()]
    nums = part_numbers_from_tracks(rows)
    for fid, n in nums.items():
        conn.execute("UPDATE media_files SET part_number=? WHERE id=?", (n, fid))
    return len(nums)


def sort_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Files of one asset in playing order: part number, then the track tag, then the natural file name.
    Rows need ``path`` and, for the track tag, ``embedded_json``; a missing key sorts as unset."""
    import os

    from .convert_audio import natural_key
    big = 10 ** 9
    nums = [track_number(f.get("embedded_json")) for f in files]
    use_tracks = len(files) > 1 and track_order_is_trustworthy(nums)
    if len(files) > 1:
        log.info("file order basis: %s", "track tag" if use_tracks else f"filename ({track_order_problem(nums)})")
    by_id = {id(f): t for f, t in zip(files, nums)}
    return sorted(files, key=lambda f: (
        f["part_number"] if f.get("part_number") is not None else big,
        by_id[id(f)] if use_tracks else big,
        natural_key(os.path.basename(f["path"]))))
