"""What must survive a restart, in the data directory: the signing key (login tokens are derived
from it, so the tokens Music Assistant stored keep working), the open playback sessions, and the
durations measured with ffprobe. Files are replaced atomically; the key file is 0600."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time
from pathlib import Path


def _write(path: Path, data: object, mode: int = 0o600) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


class Store:
    def __init__(self, data_dir: Path, session_ttl: float):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.session_ttl = session_ttl
        key_file = self.dir / "signing.key"
        if not key_file.exists():
            tmp = self.dir / f"signing.key.{secrets.token_hex(4)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
            os.replace(tmp, key_file)
        self.signing_key: bytes = key_file.read_text().strip().encode()
        self._sessions_file = self.dir / "sessions.json"
        self._durations_file = self.dir / "durations.json"
        self.sessions: dict[str, dict] = _read(self._sessions_file, {})
        d = _read(self._durations_file, {})
        self.files: dict[str, float] = d.get("files", {})      # bookdoe file id -> seconds (measured)
        self.assets: dict[str, dict] = d.get("assets", {})     # asset id -> {"duration", "at"} (known total)
        self._show_file = self.dir / "last_show.json"
        self.last_show: dict | None = _read(self._show_file, None)  # {"show": id, "at": ts}: last podcast listened to
        self.prune()

    def note_show(self, show_id: str, at: float) -> None:
        """Remember the show listened to last (bookdoe dates only episodes still in progress)."""
        if not show_id or (self.last_show and self.last_show["at"] >= at):
            return
        self.last_show = {"show": show_id, "at": at}
        _write(self._show_file, self.last_show, 0o644)

    # ---- sessions
    def prune(self) -> None:
        cutoff = time.time() - self.session_ttl
        stale = [k for k, s in self.sessions.items() if s.get("updated", 0) < cutoff]
        for k in stale:
            del self.sessions[k]
        if stale:
            self._save_sessions()

    def _save_sessions(self) -> None:
        _write(self._sessions_file, self.sessions)

    def put_session(self, sid: str, rec: dict) -> None:
        self.sessions[sid] = rec
        self.prune()
        self._save_sessions()

    def drop_session(self, sid: str) -> None:
        if self.sessions.pop(sid, None) is not None:
            self._save_sessions()

    def touch_session(self, sid: str) -> None:
        # in memory only: a restart loses at most the "last synced" time, never the session
        if sid in self.sessions:
            self.sessions[sid]["updated"] = time.time()

    def session_by_key(self, key: str) -> tuple[str, dict] | None:
        for sid, s in self.sessions.items():
            if s.get("key") == key:
                return sid, s
        return None

    # ---- durations
    def set_file_duration(self, file_id: str, seconds: float) -> None:
        self.files[file_id] = seconds
        self._save_durations()

    def note_asset(self, asset_id: str, total: float) -> bool:
        """Remember an asset's known total; True when that is news (so its updatedAt moves)."""
        old = self.assets.get(asset_id)
        if old and abs(old["duration"] - total) < 0.01:
            return False
        self.assets[asset_id] = {"duration": total, "at": time.time()}
        self._save_durations()
        return True

    def _save_durations(self) -> None:
        _write(self._durations_file, {"files": self.files, "assets": self.assets}, 0o644)
