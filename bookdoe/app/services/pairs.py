"""Two-book MP3 audiobook releases: recognise one, find where the second book starts by listening, and cut there.

A release titled "<Title A> / <Title B> by <Author> [ENG / MP3]" is several part files with no chapter marks,
and the second book starts inside one of them (issue #784). Whisper (whisper.py) transcribes whole parts, the
segment that announces book B gives the approximate place, and ffmpeg's silencedetect gives the exact cut: the
pause just before the announcement. Whisper's own times drift by 1 to 4 s, so they are never the cut point.

The download is only read. Cuts are written to a scratch folder, checked by listening to both sides, and only
then handed to the importer, so a refused release leaves nothing half-imported.
"""
from __future__ import annotations

import difflib
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import db
from . import convert_audio, packs, whisper

log = logging.getLogger(__name__)

_PAIR_RE = re.compile(r"^\s*(?P<a>.+?)\s+/\s+(?P<b>.+?)\s+by\s+(?P<author>[^\[\(]+?)\s*(?:[\[\(].*)?$", re.I)
_OPENING_SECONDS = 60.0          # a title heard this early in the first part is the opening, not book B
_CLOSING_SECONDS = 60.0          # book A's closing must be heard this long before the announcement
_MIN_PAUSE_SECONDS = 1.5
_PAUSE_REACH_SECONDS = 10.0      # with no closing heard: the pause starts at most this long before the announcement
_WHOLE_FILE_SECONDS = 5.0        # an announcement this close to a part's start: no cut, whole files
_HIT_MERGE_SECONDS = 30.0        # hits this close are one announcement
_ANNOUNCE_GAP_SECONDS = 3.0
_ANNOUNCE_SPREAD_SECONDS = 15.0  # "presents ... book number N" may run over the next two segments; the cut pause lies inside
_ANNOUNCE_RE = re.compile(r"\b(presents|listening library|book (number|\d+)|audiobook)\b")
_PRESENTS_RE = re.compile(r"\bpresents\b")
_ENJOYED_RE = re.compile(r"\b(hope you have enjoyed|enjoyed this (un)?abridged production)\b")
_CREDITS_AFTER_RE = re.compile(r"\b(directed by|edited at|copyright|all rights reserved)\b")
_CLOSING_RE = re.compile(r"\b(all rights reserved|copyright|edited at|directed by|enjoyed this)\b")
_ENJOYED_LOOKBACK_SECONDS = 15.0
_CREDITS_LOOKAHEAD_SECONDS = 30.0
_CLOSING_TOLERANCE_SECONDS = 1.0  # a pause may begin this long before the closing segment's reported end
_WORDS_CLIP_BEFORE_SECONDS = 5.0
_CLIP_HEAD_SECONDS, _CLIP_TAIL_SECONDS = 20.0, 30.0
CUT_TIMEOUT_SECONDS = 3600
SILENCE_TIMEOUT_SECONDS = 1800


class PairRefusal(ValueError):
    """The release is left for a human: its message goes to the queue."""


@dataclass(frozen=True)
class Piece:
    """One output file: `src` from `start` to `end` seconds (None = the file's own start / end)."""
    src: Path
    start: float | None = None
    end: float | None = None


def split_title(release_title: str) -> tuple[str, str, str] | None:
    """(title A, title B, author) of "A / B by Author [ENG / MP3]", or None. The bracket tail may hold a slash."""
    m = _PAIR_RE.match(release_title or "")
    if not m:
        return None
    a, b, author = (m.group(k).strip(" -:,") for k in ("a", "b", "author"))
    return (a, b, author) if a and b and author else None


def _works_titled(title: str, author: str) -> list[dict[str, Any]]:
    from . import releases
    want, who = releases.normalize(title), releases.normalize(author)
    wants = {want, releases.normalize(releases.strip_trailing_notes(title)[0])}   # catalogue titles carry "(Magic Tree House #50)"
    rows = db.all(
        "SELECT w.id,w.title,c.name FROM works w JOIN work_contributors wc ON wc.work_id=w.id AND wc.role='author' "
        "JOIN contributors c ON c.id=wc.contributor_id")
    seen, out = set(), []
    for r in rows:
        if r["id"] not in seen and ({releases.normalize(r["title"]), releases.normalize(releases.strip_trailing_notes(r["title"])[0])} & wants) and releases.normalize(r["name"]) == who:
            seen.add(r["id"])
            out.append({"work_id": r["id"], "title": r["title"]})
    return out


def pair_works(release_title: str, work_id: str, kind: str, *, names: tuple[str, ...] = ()) -> dict[str, dict[str, Any]] | None:
    """{"first": {work_id, title}, "second": {...}} when `release_title` is a two-book MP3 release of the work.

    Both titles must be works by the release's author, in one series with the wanted work, and the wanted
    work must be one of them. `names` (the download's folder name) may also carry "Books 42 & 43". A bare "Title A / Title B" with no such pair of works is just a release."""
    from . import releases
    parts = split_title(release_title)
    if kind != "audiobook" or not parts or not re.search(r"\bmp3\b", releases.normalize(release_title)):
        return None
    a, b, author = parts
    series = {r["series_id"] for r in db.all("SELECT series_id FROM series_memberships WHERE work_id=?", (work_id,))}
    found = []
    for title in (a, b):
        hit = next((w for w in _works_titled(title, author)
                    if w["work_id"] == work_id or series & {r["series_id"] for r in db.all("SELECT series_id FROM series_memberships WHERE work_id=?", (w["work_id"],))}), None)
        if not hit:
            return None
        found.append(hit)
    if found[0]["work_id"] == found[1]["work_id"] or work_id not in {w["work_id"] for w in found}:
        return None
    # numbers the release, folder or file names claim outrank catalogue positions (which may be the series' own, 14 and 15)
    numbers = next((n for n in map(release_numbers, (release_title, *names)) if n), None) \
        or _shared_positions(found[0]["work_id"], found[1]["work_id"])
    log.info("pairs: book numbers for '%s' / '%s': %s (release %r, names %r)", found[0]["title"], found[1]["title"], numbers, release_title, names)
    for w, n in zip(found, numbers):
        w["number"] = n
    return {"first": found[0], "second": found[1]}


_RELEASE_NUMBERS_RE = re.compile(r"\bbooks?\s*#?(\d{1,3})\s*(?:&|and|\+|,|/|-|–|—)\s*#?(\d{1,3})\b", re.I)
_BARE_NUMBERS_RE = re.compile(r"(?<![\d.])(\d{1,3})\s*(?:&|-|–|—)\s*(\d{1,3})(?![\d.])")


def release_numbers(release_title: str) -> tuple[int, int] | None:
    """The two book numbers a release name claims ("Books 42 & 43"), in the order of the works, or None."""
    m = _RELEASE_NUMBERS_RE.search(release_title or "") or _BARE_NUMBERS_RE.search(release_title or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if a < b else None


def _shared_positions(work_a: str, work_b: str) -> tuple[int | None, int | None]:
    """The series positions (whole numbers) of two works in the series they share, or (None, None)."""
    rows = {w: {r["series_id"]: r["position"] for r in db.all("SELECT series_id,position FROM series_memberships WHERE work_id=?", (w,))}
            for w in (work_a, work_b)}
    for sid in sorted(set(rows[work_a]) & set(rows[work_b])):
        got = []
        for w in (work_a, work_b):
            m = re.fullmatch(r"\s*(\d{1,3})(?:\.0+)?\s*", str(rows[w][sid] or ""))
            got.append(int(m.group(1)) if m else None)
        if None not in got:
            return got[0], got[1]
    return None, None


# --- listening -----------------------------------------------------------------------------------------------

def _norm(text: str) -> str:
    from . import releases
    return releases.normalize(text)


_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def number_forms(n: int) -> list[str]:
    """How `n` may be written in a transcript, normalised: "43" and "forty three"."""
    forms = [str(n)]
    if 0 <= n < 20:
        forms.append(_ONES[n])
    elif n < 100:
        forms.append(_TENS[n // 10] + (f" {_ONES[n % 10]}" if n % 10 else ""))
    elif n < 1000:
        rest = number_forms(n % 100)[1:] if n % 100 else []
        forms.append(f"{_ONES[n // 100]} hundred" + (f" {rest[0]}" if rest else ""))
    return forms


_ANY_NUMBER = "|".join(sorted({f for n in range(200) for f in number_forms(n)}, key=len, reverse=True))
_MARKER_RE = re.compile(rf"\b(presents|listening library)\b.{{0,120}}?\bbook (number )?(?P<n>{_ANY_NUMBER})\b")
_BOOK_NUMBER_RE = re.compile(rf"\bbook number (?P<n>{_ANY_NUMBER})\b")


def spoken_number(text: str) -> str | None:
    """The number after "book number" in normalised `text`, as spoken ("43", "forty three"), or None."""
    m = _BOOK_NUMBER_RE.search(text)
    return m.group("n") if m else None


def _same_number(a: str, b: str) -> bool:
    return a == b or any(a in f and b in f for f in map(number_forms, range(200)))


def _words_match(want: list[str], got: list[str]) -> bool:
    """Whether `got` starts with the words `want`, each tolerating a Whisper misspelling ("leprechaun" / "leprechan")."""
    return len(got) >= len(want) and all(w == g or (len(w) > 4 and difflib.SequenceMatcher(None, w, g).ratio() >= 0.85)
                                         for w, g in zip(want, got))


def title_hits(segments: list[dict[str, Any]], title: str) -> list[int]:
    """Indexes of the segments where `title` begins: whole in one segment, or split over up to three."""
    want = _norm(title).split()
    if not want:
        return []
    words = [_norm(s["text"]).split() for s in segments]
    hits = []
    for i, ws in enumerate(words):
        for k in range(len(ws)):
            # the title begins at word k of segment i and may run on into the next two segments
            tail = ws[k:] + [w for nxt in words[i + 1:i + 3] for w in nxt]
            if _words_match(want, tail):
                hits.append(i)
                break
        else:
            # a segment that ends on the title's opening words, the rest being in the next ones
            for k in range(1, min(len(ws), len(want) - 1) + 1):
                if _words_match(want[:k], ws[-k:]) and _words_match(want, ws[-k:] + [w for nxt in words[i + 1:i + 3] for w in nxt]):
                    hits.append(i)
                    break
    return sorted(set(hits))


def marker_hits(segments: list[dict[str, Any]]) -> list[int]:
    """Indexes of the segments where "presents ... book number <any number>" begins (it may run over the next two segments).

    The spoken number is not compared with a catalogue position: the recording says 43 where the series says 15."""
    rx = _MARKER_RE
    texts = [_norm(s["text"]) for s in segments]
    return [i for i, t in enumerate(texts) if re.search(r"\b(presents|listening library)\b", t)
            and rx.search(" ".join(texts[i:i + 3]))]


def is_credits_mention(segments: list[dict[str, Any]], i: int) -> bool:
    """Whether the mention in segment `i` belongs to a closing credits ("I hope you have enjoyed ...", "directed by ...")."""
    seg = segments[i]
    for j, other in enumerate(segments):
        text = _norm(other["text"])
        if j <= i and other["end"] >= seg["start"] - _ENJOYED_LOOKBACK_SECONDS and _ENJOYED_RE.search(text):
            return True
        if j > i and other["start"] <= seg["start"] + _CREDITS_LOOKAHEAD_SECONDS and _CREDITS_AFTER_RE.search(text):
            return True
    return False


def _is_announcing(segments: list[dict[str, Any]], i: int) -> bool:
    """Whether segment `i` (or the one before it, when the title is in the next) says "... presents ...":
    the announcement wins over the credits-mention rule. A bare "Listening Library" does not count: the closing
    credits say "Listening Library, a division of ..."."""
    return any(_PRESENTS_RE.search(_norm(s["text"])) for s in segments[max(0, i - 1):i + 1])


def _announcement_end(segments: list[dict[str, Any]], i: int, g: int, title: str) -> float:
    """Where the announcement ends: the end of the first segment (from the hit `g` on) that completes "presents ... book number N"
    or names the title. The text after it is book B's own, and a pause there is not the cut."""
    want = f" {_norm(title)} "
    for j in range(g, min(g + 3, len(segments))):
        text = " ".join(_norm(s["text"]) for s in segments[i:j + 1])
        if _MARKER_RE.search(text) or want in f" {text} ":
            return float(segments[j]["end"])
    return float(max(s["end"] for s in segments[i:g + 3] if s["start"] <= segments[g]["start"] + _ANNOUNCE_SPREAD_SECONDS))


def find_announcements(segments: list[dict[str, Any]], first_title: str, second_title: str, *, first_part: bool,
                       first_number: int | None = None, second_number: int | None = None, label: str = "") -> list[dict[str, Any]]:
    """The places where book B is announced in one part's segments (usually none or one).

    A segment announces book B when it holds "presents ... book number N" (only when B's position N is known)
    or B's title, and is not a mention inside closing credits. A candidate whose preceding segments do not
    close book A is dropped. Every drop is logged. `start` is the first word of the announcement
    ("Listening Library presents ..."), not of the title inside it; `end` is where its segment ends;
    `closing_end` is where book A's last closing segment ends (None when none is heard)."""
    raw = set(title_hits(segments, second_title)) | set(marker_hits(segments))
    hits = []
    for i in sorted(raw):
        text = segments[i]["text"]
        if first_part and segments[i]["start"] < _OPENING_SECONDS:
            log.info("pairs: %s: dropped %.2f s %r: the opening of the first part", label, segments[i]["start"], text)
        elif not _is_announcing(segments, i) and is_credits_mention(segments, i):
            log.info("pairs: %s: dropped %.2f s %r: a mention inside closing credits", label, segments[i]["start"], text)
        else:
            hits.append(i)
    groups: list[int] = []
    for i in hits:
        if not groups or segments[i]["start"] - segments[groups[-1]]["start"] > _HIT_MERGE_SECONDS:
            groups.append(i)
    out = []
    for g in groups:
        i = g
        while (i > 0 and segments[i]["start"] - segments[i - 1]["end"] < _ANNOUNCE_GAP_SECONDS
               and _ANNOUNCE_RE.search(_norm(segments[i - 1]["text"])) and not _CLOSING_RE.search(_norm(segments[i - 1]["text"]))):
            i -= 1
        start = float(segments[i]["start"])
        closing_segs = [s for s in segments[:i] if _CLOSING_RE.search(_norm(s["text"])) and s["end"] >= start - _CLOSING_SECONDS]
        if start > _WHOLE_FILE_SECONDS:
            closing = " ".join(_norm(s["text"]) for s in segments if start - _CLOSING_SECONDS <= s["end"] <= start + 1 and s["start"] < start)
            ok = f" {_norm(first_title)} " in f" {closing} " or "all rights reserved" in closing or spoken_number(closing) is not None
            if not ok:
                log.info("pairs: %s: dropped %.2f s %r: the end of '%s' is not heard before it", label, start, segments[i]["text"], first_title)
                continue
            said_a = spoken_number(closing)
            said_b = spoken_number(" ".join(_norm(s["text"]) for s in segments[i:g + 3]))
            if said_a and said_b and _same_number(said_a, said_b):
                log.info("pairs: %s: dropped %.2f s %r: it says book number %s, the same as the closing before it", label, start, segments[i]["text"], said_b)
                continue
        log.info("pairs: %s: candidate at %.2f s %r (segment %d, title at %.2f s; numbers from the release %s / %s)",
                 label, start, segments[i]["text"], i, segments[g]["start"], first_number, second_number)
        out.append({"start": start, "title_at": float(segments[g]["start"]), "end": _announcement_end(segments, i, g, second_title),
                    "first_end": _sentence_end(segments, i, g), "text": segments[i]["text"], "closing_end": float(closing_segs[-1]["end"]) if closing_segs else None,
                    "index": i})
    return out


def _sentence_end(segments: list[dict[str, Any]], i: int, g: int) -> float:
    """Where the announcement sentence ends: the end of the first segment (from the one holding its title or marker, at most two
    after) by which "book number <n>" is said; else the end of segment `g`. Whisper may split the sentence over segments."""
    for j in range(g, min(g + 3, len(segments))):
        if _MARKER_RE.search(" ".join(_norm(s["text"]) for s in segments[i:j + 1])):
            return float(segments[j]["end"])
    return float(segments[g]["end"])


def parse_silences(stderr: str) -> list[tuple[float, float]]:
    """(start, end) of each pause in ffmpeg silencedetect output; a pause still open at the end is dropped."""
    out, start = [], None
    for line in (stderr or "").splitlines():
        m = re.search(r"silence_start:\s*(-?[\d.]+)", line)
        if m:
            start = float(m.group(1))
            continue
        m = re.search(r"silence_end:\s*([\d.]+)", line)
        if m and start is not None:
            out.append((start, float(m.group(1))))
            start = None
    return out


def detect_silences(src: Path) -> list[tuple[float, float]]:
    """Pauses of at least 1.5 s in `src` (ffmpeg silencedetect, -35 dB)."""
    cmd = [convert_audio.tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "info", "-i", str(src), "-vn",
           "-af", f"silencedetect=noise=-35dB:d={_MIN_PAUSE_SECONDS}", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=SILENCE_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise PairRefusal("ffmpeg timed out looking for pauses in the audio") from exc
    if p.returncode != 0:
        raise PairRefusal(f"ffmpeg could not look for pauses in the audio: {convert_audio.trim(p.stderr)}")
    return parse_silences(p.stderr)


def _middle(gap: tuple[float, float]) -> float:
    return round((gap[0] + gap[1]) / 2, 3)


def candidate_gaps(found: dict[str, Any], silences: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Pauses of 1.5 s or more between the end of book A's last closing segment and the end of the announcement sentence:
    a pause that starts after the announcement sentence is over is never the boundary."""
    if found["closing_end"] is not None:
        low = found["closing_end"] - _CLOSING_TOLERANCE_SECONDS
    else:
        low = found["start"] - _PAUSE_REACH_SECONDS
    return [(s, e) for s, e in silences if e - s >= _MIN_PAUSE_SECONDS and s >= low and s < found.get("first_end", found["end"])]


def cut_point(found: dict[str, Any], silences: list[tuple[float, float]], src: Path | None = None) -> float | None:
    """Where to cut: the middle of the one pause between book A's closing and the announcement.

    With several such pauses, the word times of a clip around them place the first word of the announcement
    and the pause ending nearest before it wins; with no word times, the earliest pause (the credits end, then
    the first real pause is the boundary)."""
    gaps = candidate_gaps(found, silences)
    if not gaps:
        return None
    if len(gaps) == 1:
        return _middle(gaps[0])
    first_word = _first_word_at(found, gaps, src) if src is not None else None
    if first_word is not None:
        before = [g for g in gaps if g[1] <= first_word + 0.25]
        if before:
            return _middle(max(before, key=lambda g: g[1]))
    log.info("pairs: %d pauses before the announcement and no word times; taking the earliest", len(gaps))
    return _middle(min(gaps, key=lambda g: g[0]))


def _first_word_at(found: dict[str, Any], gaps: list[tuple[float, float]], src: Path) -> float | None:
    """Start of the announcement's first word in `src`, from word timestamps of a clip around the pauses, or None."""
    begin = max(0.0, min(g[0] for g in gaps) - _WORDS_CLIP_BEFORE_SECONDS)
    try:
        words = whisper.transcribe_words(src, start=begin, length=found["end"] - begin + _WORDS_CLIP_BEFORE_SECONDS)
    except whisper.WhisperError as exc:
        log.info("pairs: no word times (%s)", exc)
        return None
    if not words:
        return None
    want = _norm(found["text"]).split()[:2]
    norm = [_norm(w["word"]) for w in words]
    low = min(g[0] for g in gaps)
    for k, w in enumerate(norm):
        if w == (want[0] if want else None) and words[k]["start"] + begin >= low and (len(want) < 2 or k + 1 >= len(norm) or norm[k + 1] == want[1]):
            return float(words[k]["start"]) + begin
    return None


def _log_near_mentions(label: str, segments: list[dict[str, Any]], title: str, *, radius: float = 30.0) -> None:
    """A part with no announcement: log every segment within `radius` s of "book number" or the title's first word."""
    words = title.split()
    first = words[0].lower() if words else ""
    marks = [s["start"] for s in segments if "book number" in s["text"].lower() or (first and first in s["text"].lower())]
    if not marks:
        return
    for s in segments:
        if any(abs(s["start"] - m) <= radius or abs(s["end"] - m) <= radius for m in marks):
            log.info("pairs: %s: near a mention %.2f-%.2f s %r", label, s["start"], s["end"], s["text"])


def plan(files: list[Path], first_title: str, second_title: str, *, first_number: int | None = None,
         second_number: int | None = None) -> tuple[list[Piece], list[Piece]]:
    """The pieces of book A and of book B, in order. Raises PairRefusal when book B cannot be placed.

    Every part is transcribed and the candidates of all parts are weighed together: a failing candidate in one
    part never hides a good one in another."""
    if len(files) < 2:
        raise PairRefusal("A two-book release needs at least two part files")
    durations = []
    for f in files:
        dur = packs.probe_chapters(f)[1]
        if not dur:
            raise PairRefusal(f"Could not read the length of {f.name}")
        durations.append(dur)
    candidates: list[tuple[int, dict[str, Any]]] = []
    for idx in range(len(files)):
        try:
            segments = whisper.transcribe(files[idx])
        except whisper.WhisperError as exc:
            raise PairRefusal(str(exc)) from exc
        announced = find_announcements(segments, first_title, second_title, first_part=idx == 0, first_number=first_number,
                                       second_number=second_number, label=files[idx].name)
        log.info("pairs: %s: %d segments, %d announcement(s) of '%s'", files[idx].name, len(segments), len(announced), second_title)
        if not announced:
            _log_near_mentions(files[idx].name, segments, second_title)
        for found in announced:
            if idx == 0:
                log.info("pairs: %s: dropped %.2f s %r: announced in the first part; book 1 would be empty", files[idx].name, found["start"], found["text"])
                continue
            candidates.append((idx, found))
    if not candidates:
        raise PairRefusal(f"'{second_title}' is not announced in any part of the release")
    if len(candidates) > 1:
        where = ", ".join(f"{files[i].name} at {f['start']:.0f} s" for i, f in sorted(candidates, key=lambda c: (c[0], c[1]["start"])))
        raise PairRefusal(f"'{second_title}' is announced {len(candidates)} times ({where}); the start of book 2 is ambiguous")
    idx, found = candidates[0]
    if found["start"] <= _WHOLE_FILE_SECONDS:
        log.info("pairs: book 2 '%s' starts with %s (announcement %.2f s %r)", second_title, files[idx].name, found["start"], found["text"])
        return [Piece(f) for f in files[:idx]], [Piece(f) for f in files[idx:]]
    cut = cut_point(found, detect_silences(files[idx]), files[idx])
    if cut is None:
        raise PairRefusal(f"No pause of {_MIN_PAUSE_SECONDS} s or more between the end of '{first_title}' and the announcement of '{second_title}' at {found['start']:.0f} s")
    log.info("pairs: numbers from the release %s / %s; the announcement at %.2f s in %s won", first_number, second_number, found["start"], files[idx].name)
    log.info("pairs: book 2 '%s' starts in %s at %.3f s (announcement %.2f s %r)", second_title, files[idx].name, cut, found["start"], found["text"])
    return ([Piece(f) for f in files[:idx]] + [Piece(files[idx], None, cut)],
            [Piece(files[idx], cut, None)] + [Piece(f) for f in files[idx + 1:]])


# --- cutting -------------------------------------------------------------------------------------------------

_FORMATS = {".mp3": "mp3", ".m4a": "ipod", ".m4b": "ipod"}


def cut_piece(piece: Piece, dest: Path, title: str) -> None:
    """Stream-copy the piece into `dest` with `title` in its tags; the source is only read."""
    fmt = _FORMATS.get(piece.src.suffix.lower())
    if not fmt:
        raise PairRefusal(f"Cannot cut {piece.src.suffix} files")
    cmd = [convert_audio.tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if piece.start:
        cmd += ["-ss", f"{piece.start:.3f}"]
    cmd += ["-i", str(piece.src)]
    if piece.end is not None:
        cmd += ["-t", f"{piece.end - (piece.start or 0.0):.3f}"]
    cmd += ["-map", "0:a", "-map", "0:v?", "-c", "copy", "-map_metadata", "0", "-metadata", f"title={title}", "-f", fmt, str(dest)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=CUT_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        dest.unlink(missing_ok=True)
        raise PairRefusal("ffmpeg timed out cutting the release") from exc
    if p.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise PairRefusal(f"ffmpeg could not cut the release: {convert_audio.trim(p.stderr)}")


def check_cut(first_last: Path, second_first: Path, first_title: str, second_title: str, *, first_number: int | None = None,
              second_number: int | None = None) -> None:
    """Listen to both sides of the cut: B's first file must name B, A's last file must end on A's closing."""
    try:
        head = " ".join(_norm(s["text"]) for s in whisper.transcribe(second_first, start=0.0, length=_CLIP_HEAD_SECONDS))
        tail = " ".join(_norm(s["text"]) for s in whisper.transcribe(first_last, tail=_CLIP_TAIL_SECONDS))
    except whisper.WhisperError as exc:
        raise PairRefusal(f"Could not check the cut: {exc}") from exc
    named = f" {_norm(second_title)} " in f" {head} " or bool(_MARKER_RE.search(head)) or spoken_number(head) is not None
    if not named:
        raise PairRefusal(f"Check after the cut failed: the first 20 s of book 2 do not name '{second_title}'")
    ends = f" {_norm(first_title)} " in f" {tail} " or "rights reserved" in tail or spoken_number(tail) is not None
    if not ends:
        raise PairRefusal(f"Check after the cut failed: the last 30 s of book 1 do not end with '{first_title}' or its credits")


def split_release(files: list[Path], first_title: str, second_title: str, scratch: Path, *, first_number: int | None = None,
                  second_number: int | None = None) -> tuple[list[Path], list[Path]]:
    """Cut the release into two books under `scratch` (made here); returns each book's files in order.

    Raises PairRefusal, having left nothing behind, when book B cannot be placed or the check fails."""
    first, second = plan(files, first_title, second_title, first_number=first_number, second_number=second_number)
    out: list[list[Path]] = []
    scratch.mkdir(parents=True, exist_ok=True)
    for n, (pieces, title) in enumerate(((first, first_title), (second, second_title)), 1):
        paths = []
        for i, piece in enumerate(pieces, 1):
            dest = scratch / f"book{n}-{i:03d}{piece.src.suffix.lower()}"
            cut_piece(piece, dest, title)
            paths.append(dest)
        out.append(paths)
    check_cut(out[0][-1], out[1][0], first_title, second_title, first_number=first_number, second_number=second_number)
    return out[0], out[1]


def scratch_dir(root: Path) -> Path:
    """A fresh scratch folder inside the library root, so the later move is a rename."""
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=".bookdoe-pair-", dir=root))
