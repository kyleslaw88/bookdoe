"""Multi-book audiobook packs: recognise one that covers a wanted book, and cut that book out of it.

Only an M4B whose chapter marks name each book ("Book 3: The Mummies in the Morning") can be cut
reliably, so only that kind of pack is supported here. Two-book MP3 releases have no marks; they are split
by listening for the second book's announcement (pairs.py, issue #784).

The download itself is read, never written: the cut goes to a new file in the managed library.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from . import convert_audio

log = logging.getLogger(__name__)

_RANGE_RE = re.compile(r"\bbooks?\s*(\d+)\s*(?:-|–|—|to)\s*(\d+)\b", re.I)
_BOOK_MARK_RE = re.compile(r"^\s*Book\s+(\d+)\s*:\s*([^:]+?)\s*$", re.I)   # "Book 2: The Knight at Dawn", not "Book 2: T: Chapter 1"
CUT_TIMEOUT_SECONDS = 3600


def pack_range(title: str) -> tuple[int, int] | None:
    """The (first, last) book numbers a release title claims ("Books 1-8"), or None."""
    m = _RANGE_RE.search(title or "")
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2))
    return (lo, hi) if 0 < lo < hi else None


def _position(value: Any) -> int | None:
    m = re.match(r"\s*(\d+)(?:\.0+)?\s*$", str(value if value is not None else ""))
    return int(m.group(1)) if m else None


def pack_covers(release_title: str, series: list[dict[str, Any]], kind: str) -> bool:
    """True when an M4B pack named in `release_title` holds a book of one of the work's series.

    The series name must be in the title and the work's position inside the claimed range.
    Graphic-novel collections are not audiobooks of the work, whatever they are numbered."""
    from . import releases   # late: releases imports this module's callers
    if kind != "audiobook":
        return False
    rng = pack_range(release_title)
    n = releases.normalize(release_title)
    if not rng or "graphic" in n or not re.search(r"\bm4b\b", n):
        return False
    for s in series:
        pos, name = _position(s.get("position")), releases.normalize(s.get("name"))
        if pos and name and name in n and rng[0] <= pos <= rng[1]:
            return True
    return False


def book_marks(chapters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The chapters that start a book, in file order: number, title, start and end seconds."""
    marks = []
    for c in chapters:
        m = _BOOK_MARK_RE.match(c.get("title") or "")
        if m and c.get("start") is not None:
            marks.append({"number": int(m.group(1)), "title": m.group(2), "start": float(c["start"])})
    marks.sort(key=lambda x: x["start"])
    return marks


def plan_cut(chapters: list[dict[str, Any]], duration: float | None, position: Any, title: str) -> dict[str, Any] | None:
    """Where the wanted book starts and ends in the pack, or None when no mark names it.

    A book mark matches by the work's series position, and must also carry the work's title
    when the work has one on file that differs (numbering can differ between editions)."""
    from . import releases
    marks = book_marks(chapters)
    want_pos, want_title = _position(position), releases.normalize(title)
    hits = [m for m in marks if releases.normalize(m["title"]) == want_title] \
        or [m for m in marks if want_pos is not None and m["number"] == want_pos]
    if len(hits) != 1:
        return None
    hit = hits[0]
    later = [m["start"] for m in marks if m["start"] > hit["start"]]
    end = min(later) if later else duration
    if end is None or end <= hit["start"]:
        return None
    return {"start": hit["start"], "end": end, "book_title": hit["title"], "number": hit["number"]}


def probe_chapters(src: Path) -> tuple[list[dict[str, Any]], float | None]:
    """(chapters, duration) from ffprobe; raises ValueError when the file cannot be read."""
    try:
        p = subprocess.run([convert_audio.tool("ffprobe"), "-v", "error", "-print_format", "json", "-show_format", "-show_chapters", str(src)],
                           capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired, convert_audio.ConversionError) as exc:
        raise ValueError(f"Could not read the pack's chapters: {exc}") from exc
    if p.returncode != 0:
        raise ValueError(f"Could not read the pack's chapters: {convert_audio.trim(p.stderr)}")
    data = json.loads(p.stdout or "{}")
    chapters = [{"start": float(c["start_time"]), "end": float(c["end_time"]), "title": (c.get("tags") or {}).get("title")}
                for c in data.get("chapters") or [] if c.get("start_time") is not None]
    duration = (data.get("format") or {}).get("duration")
    return chapters, float(duration) if duration else None


def cut_book(src: Path, dest: Path, cut: dict[str, Any], title: str) -> None:
    """Copy the audio between the cut points into `dest` (stream copy, no re-encode), atomically."""
    tmp = dest.with_suffix(dest.suffix + ".bookdoe-part")
    cmd = [convert_audio.tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-y",
           "-ss", f"{cut['start']:.3f}", "-to", f"{cut['end']:.3f}", "-i", str(src),
           "-map", "0:a", "-map", "0:v?", "-c", "copy", "-map_metadata", "-1",
           "-metadata", f"title={title}", "-f", "ipod", str(tmp)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=CUT_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        tmp.unlink(missing_ok=True)
        raise ValueError("ffmpeg timed out cutting the book out of the pack") from exc
    if p.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"ffmpeg could not cut the book out of the pack: {convert_audio.trim(p.stderr)}")
    tmp.replace(dest)


def split_for_work(src: Path, dest: Path, position: Any, title: str) -> dict[str, Any]:
    """Cut the work's book out of the pack at `src` into `dest`; ValueError when no chapter mark names it."""
    chapters, duration = probe_chapters(src)
    cut = plan_cut(chapters, duration, position, title)
    if not cut:
        raise ValueError(f"The pack has no chapter mark naming '{title}' (book {position}); it cannot be split")
    cut_book(src, dest, cut, title)
    return cut
