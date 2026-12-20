from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import settings


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def create_backup(*, retention: int | None = None, prefix: str = 'bookdoe') -> dict[str, Any]:
    """Create a transactionally consistent SQLite backup and verify it before publishing.

    The source database remains online. A temporary database is written via SQLite's
    backup API, integrity-checked, fsynced by SQLite/OS close semantics, then atomically
    renamed into the backup directory. A sidecar manifest contains checksum and metadata.
    """
    retention = settings.backup_retention if retention is None else max(1, int(retention))
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    final = settings.backup_dir / f'{prefix}-{stamp}.db'
    temp = settings.backup_dir / f'.{final.name}.tmp'
    manifest = final.with_suffix('.json')

    for p in (temp,):
        p.unlink(missing_ok=True)

    src = sqlite3.connect(str(settings.db_path), timeout=30)
    dst = sqlite3.connect(str(temp), timeout=30)
    try:
        src.execute('PRAGMA busy_timeout=30000')
        src.backup(dst, pages=256, sleep=0.05)
        check = dst.execute('PRAGMA integrity_check').fetchone()
        if not check or check[0] != 'ok':
            raise RuntimeError(f'Backup integrity check failed: {check[0] if check else "no result"}')
        dst.commit()
    finally:
        dst.close()
        src.close()

    temp.replace(final)
    payload = {
        'version': 1,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'database': final.name,
        'size_bytes': final.stat().st_size,
        'sha256': _sha256(final),
        'source': str(settings.db_path),
    }
    manifest.write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n')

    # Only this prefix's own timestamped files take part in rotation. `bookdoe-*.db`
    # also matched `bookdoe-predeploy-*.db` written by the deploy automation, which
    # crowded real daily backups out of the retention window (review 2026-10-10, A1).
    backups = sorted(_own_backups(prefix), key=lambda p: p.stat().st_mtime, reverse=True)
    removed: list[str] = []
    for old in backups[retention:]:
        removed.append(old.name)
        old.unlink(missing_ok=True)
        old.with_suffix('.json').unlink(missing_ok=True)

    payload['retention'] = retention
    payload['removed'] = removed
    return payload


_STAMP = re.compile(r'^(?P<prefix>.+)-(?P<stamp>\d{8}T\d{6}Z)\.db$')


def _own_backups(prefix: str) -> list[Path]:
    """Backups created by create_backup() under this prefix: `<prefix>-<UTC stamp>.db`."""
    out = []
    for p in settings.backup_dir.glob(f'{prefix}-*.db'):
        m = _STAMP.match(p.name)
        if m and m.group('prefix') == prefix:
            out.append(p)
    return out


def create_openreads_backup(*, retention: int | None = None) -> dict[str, Any] | None:
    """Back up OpenReads' database (field locks, manual mappings) when it is mounted.

    Returns None when BOOKDOE_OPENREADS_DB_PATH is unset or the file is absent.
    Same online backup + integrity check + manifest as create_backup, prefix
    ``openreads`` with its own retention so it never prunes (or is pruned by)
    bookdoe's backups. The source is opened read-only, so a read-only mount works.
    """
    source = settings.openreads_db_path
    if not source or not Path(source).is_file():
        return None
    retention = settings.backup_retention if retention is None else max(1, int(retention))
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    final = settings.backup_dir / f'openreads-{stamp}.db'
    temp = settings.backup_dir / f'.{final.name}.tmp'
    temp.unlink(missing_ok=True)

    uri = f'file:{Path(source).resolve()}?mode=ro'
    src = sqlite3.connect(uri, uri=True, timeout=30)
    dst = sqlite3.connect(str(temp), timeout=30)
    try:
        src.execute('PRAGMA busy_timeout=30000')
        src.backup(dst, pages=256, sleep=0.05)
        check = dst.execute('PRAGMA integrity_check').fetchone()
        if not check or check[0] != 'ok':
            raise RuntimeError(f'OpenReads backup integrity check failed: {check[0] if check else "no result"}')
        dst.commit()
    except Exception:
        dst.close()
        src.close()
        temp.unlink(missing_ok=True)
        raise
    dst.close()
    src.close()

    temp.replace(final)
    payload = {
        'version': 1,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'database': final.name,
        'size_bytes': final.stat().st_size,
        'sha256': _sha256(final),
        'source': str(source),
    }
    final.with_suffix('.json').write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n')

    backups = sorted(settings.backup_dir.glob('openreads-*.db'), key=lambda p: p.stat().st_mtime, reverse=True)
    removed: list[str] = []
    for old in backups[retention:]:
        removed.append(old.name)
        old.unlink(missing_ok=True)
        old.with_suffix('.json').unlink(missing_ok=True)
    payload['retention'] = retention
    payload['removed'] = removed
    return payload


def list_backups() -> list[dict[str, Any]]:
    """Every .db in the backup directory, whoever wrote it, newest first.

    Files without a manifest (foreign copies such as the deploy automation's) are
    listed with sha256 None so an operator can see them, but they are never rotated."""
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for dbfile in sorted(settings.backup_dir.glob('*.db'), key=lambda p: p.stat().st_mtime, reverse=True):
        sidecar = dbfile.with_suffix('.json')
        data: dict[str, Any] = {}
        if sidecar.exists():
            try:
                data = json.loads(sidecar.read_text())
            except Exception:
                data = {}
        items.append({
            'database': dbfile.name,
            'size_bytes': dbfile.stat().st_size,
            'mtime': dbfile.stat().st_mtime,
            'sha256': data.get('sha256'),
            'created_at': data.get('created_at'),
        })
    return items


def history(limit: int | None = None) -> list[dict[str, Any]]:
    """The newest ``limit`` backups (default BOOKDOE_BACKUP_HISTORY) with timestamp and size."""
    limit = settings.backup_history if limit is None else int(limit)
    items = list_backups()[:max(1, limit)]
    for item in items:
        if not item['created_at']:
            item['created_at'] = datetime.fromtimestamp(item['mtime'], timezone.utc).isoformat()
    return items


class RestoreError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


RESTORE_TOKEN_TTL = 600
# A restore replaces every row, so the upload alone is not enough: the caller first asks for a
# short-lived token bound to its own account and sends it back with the file.
_RESTORE_TABLES = ('works', 'users', 'schema_migrations')


def _restore_sig(user_id: str, expires: int) -> str:
    return hmac.new(settings.secret_key.encode(), f'restore|{user_id}|{expires}'.encode(), hashlib.sha256).hexdigest()


def restore_token(user_id: str) -> dict[str, Any]:
    """Confirmation token for one restore by this user, valid RESTORE_TOKEN_TTL seconds."""
    expires = int(time.time()) + RESTORE_TOKEN_TTL
    return {'token': f'{expires}.{_restore_sig(user_id, expires)}', 'expires_at': expires}


def check_restore_token(token: str | None, user_id: str) -> bool:
    """True when ``token`` came from restore_token() for this user and has not expired."""
    expires, _, sig = (token or '').partition('.')
    if not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(sig, _restore_sig(user_id, int(expires)))


def _verify_upload(path: Path) -> None:
    """Raise RestoreError unless ``path`` is an intact SQLite database with bookdoe's core tables."""
    try:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        try:
            check = conn.execute('PRAGMA integrity_check').fetchone()
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise RestoreError('integrity_check_failed', f'Integrity check failed: {exc}') from exc
    if not check or check[0] != 'ok':
        raise RestoreError('integrity_check_failed', f'Integrity check failed: {check[0] if check else "no result"}')
    missing = [t for t in _RESTORE_TABLES if t not in tables]
    if missing:
        raise RestoreError('not_bookdoe', f'Not a bookdoe database (missing tables: {", ".join(missing)})')


def _copy_into_live(source: Path) -> None:
    """Overwrite the live database page by page via the backup API: unlike a file swap this
    keeps the WAL consistent for connections other requests have open."""
    src = sqlite3.connect(f'file:{source}?mode=ro', uri=True, timeout=30)
    dst = sqlite3.connect(str(settings.db_path), timeout=30)
    try:
        dst.execute('PRAGMA busy_timeout=30000')
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def restore_database(data: bytes) -> dict[str, Any]:
    """Verify an uploaded database and replace the live one with it.

    The live database is first saved as a ``prerestore`` backup. After the copy the schema
    is brought up to date (init_db); if that fails the pre-restore copy is put back."""
    from .. import db

    if not data:
        raise RestoreError('integrity_check_failed', 'Integrity check failed: the upload is empty')
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    upload = settings.backup_dir / f'.restore-upload-{uuid.uuid4().hex}.tmp'
    try:
        upload.write_bytes(data)
        _verify_upload(upload)
        with db._lock:
            pre = create_backup(prefix='prerestore', retention=settings.migration_backup_retention)
            try:
                _copy_into_live(upload)
            except sqlite3.Error as exc:
                raise RestoreError('restore_failed', f'The database refused the restore: {exc}') from exc
            try:
                db.init_db()
            except Exception as exc:
                _copy_into_live(settings.backup_dir / pre['database'])
                raise RestoreError('restore_failed', f'The restored database could not be upgraded, the previous one is back: {exc}') from exc
    finally:
        upload.unlink(missing_ok=True)
    return {
        'restored': True,
        'size_bytes': len(data),
        'sha256': hashlib.sha256(data).hexdigest(),
        'pre_restore_backup': pre['database'],
    }
