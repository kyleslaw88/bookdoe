"""Speech-to-text through the LiteLLM gateway (POST {BOOKDOE_LLM_BASE_URL}/audio/transcriptions).

Used only to find where the second book of a two-book MP3 release starts (pairs.py). Audio is down-mixed
to mono 16 kHz at a low bitrate first, and goes to the configured gateway and nowhere else.
"""
from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx

from ..config import settings
from . import convert_audio

log = logging.getLogger(__name__)

DOWNMIX_TIMEOUT_SECONDS = 1800


class WhisperError(ValueError):
    """The audio could not be down-mixed or transcribed."""


def configured() -> bool:
    return bool(settings.llm_base_url and settings.whisper_model)


def _key() -> str:
    return settings.whisper_api_key or settings.llm_api_key


def downmix(src: Path, dest: Path, *, start: float | None = None, length: float | None = None, tail: float | None = None) -> None:
    """Mono 16 kHz 24 kbit/s MP3 of `src` (or of one clip of it: from `start` for `length`, or its last `tail` seconds)."""
    cmd = [convert_audio.tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if tail is not None:
        cmd += ["-sseof", f"-{tail:.3f}"]
    elif start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if length is not None:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-b:a", "24k", "-f", "mp3", str(dest)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=DOWNMIX_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise WhisperError("ffmpeg timed out preparing audio for transcription") from exc
    if p.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        raise WhisperError(f"ffmpeg could not prepare audio for transcription: {convert_audio.trim(p.stderr)}")


def _request(audio: Path, extra: dict[str, str]) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {_key()}"} if _key() else {}
    try:
        with audio.open("rb") as fh, httpx.Client(base_url=settings.llm_base_url, timeout=settings.whisper_timeout) as client:
            r = client.post("/audio/transcriptions", headers=headers, files={"file": (audio.name, fh, "audio/mpeg")},
                            data={"model": settings.whisper_model, "response_format": "verbose_json", **extra})
            r.raise_for_status()
            data = r.json()
    except Exception as exc:
        raise WhisperError(f"Transcription failed: {exc}") from exc
    return data


def _post(audio: Path) -> list[dict[str, Any]]:
    data = _request(audio, {})
    return [{"start": float(s["start"]), "end": float(s["end"]), "text": str(s.get("text") or "").strip()}
            for s in data.get("segments") or []]


def _window(start: float | None, length: float | None, tail: float | None) -> str:
    if tail is not None:
        return f"last {tail:.0f} s"
    if length is not None:
        return f"{start or 0.0:.0f} s + {length:.0f} s"
    return f"from {start:.0f} s" if start else "whole part"


def transcribe(src: Path, *, start: float | None = None, length: float | None = None, tail: float | None = None) -> list[dict[str, Any]]:
    """Segments [{start, end, text}] (seconds, relative to the clip) of `src`, or of one clip of it. One log line per call."""
    if not configured():
        raise WhisperError("Whisper is not configured (BOOKDOE_WHISPER_MODEL)")
    what = f"{src.name} ({_window(start, length, tail)})"
    try:
        with tempfile.TemporaryDirectory(prefix="bookdoe-whisper-") as tmp:
            small = Path(tmp) / "audio.mp3"
            downmix(src, small, start=start, length=length, tail=tail)
            segments = _post(small)
    except WhisperError as exc:
        log.info("whisper: %s: failed: %s", what, exc)
        raise
    log.info("whisper: %s: %d segments, last ends at %.1f s", what, len(segments), segments[-1]["end"] if segments else 0.0)
    return segments


def transcribe_words(src: Path, *, start: float, length: float) -> list[dict[str, Any]] | None:
    """Words [{start, end, word}] (seconds, relative to the clip from `start` for `length`), or None when the gateway returns no `words` (top-level or inside the segments)."""
    if not configured():
        raise WhisperError("Whisper is not configured (BOOKDOE_WHISPER_MODEL)")
    with tempfile.TemporaryDirectory(prefix="bookdoe-whisper-") as tmp:
        small = Path(tmp) / "audio.mp3"
        downmix(src, small, start=start, length=length)
        data = _request(small, {"timestamp_granularities[]": "word"})
    words = data.get("words")
    if not isinstance(words, list) or not words:   # the gateway nests them in each segment
        words = [w for seg in data.get("segments") or [] if isinstance(seg, dict) for w in seg.get("words") or []]
    log.info("whisper: %s (%.0f s + %.0f s, words): %d words", src.name, start, length, len(words) if isinstance(words, list) else 0)
    if not isinstance(words, list) or not words:
        return None
    try:
        return [{"start": float(w["start"]), "end": float(w["end"]), "word": str(w.get("word") or "")} for w in words]
    except (KeyError, TypeError, ValueError):
        return None
