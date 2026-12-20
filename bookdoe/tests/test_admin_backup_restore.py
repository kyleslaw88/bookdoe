"""#300: admin backup download, restore with integrity check and confirmation token, backup history, WAL mode."""
import contextlib
import sqlite3

from fastapi.testclient import TestClient

from app import db
from app.config import settings
from app.main import app
from app.services import backup


def _tables(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _history_details(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return {r[0] for r in conn.execute("SELECT message FROM history WHERE event_type='test'")}


def _token(c):
    r = c.post('/api/v1/admin/restore/token')
    assert r.status_code == 200
    return r.json()['token']


def test_wal_mode_enabled():
    with TestClient(app) as c:
        assert c.get('/health').status_code == 200
        with contextlib.closing(db.connect()) as conn:
            assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
    # Persistent on the file: a fresh plain connection sees WAL too.
    with contextlib.closing(sqlite3.connect(settings.db_path)) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'


def test_backup_creates_valid_sqlite(tmp_path):
    db.add_history('test', 'in the snapshot')
    with TestClient(app) as c:
        r = c.post('/api/v1/admin/backup')
    assert r.status_code == 200
    assert 'attachment' in r.headers['content-disposition'] and '.db' in r.headers['content-disposition']
    out = tmp_path / 'download.db'
    out.write_bytes(r.content)
    with contextlib.closing(sqlite3.connect(out)) as conn:
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert _tables(out) == _tables(settings.db_path)
    with contextlib.closing(sqlite3.connect(out)) as snap, contextlib.closing(db.connect()) as live:
        for table in _tables(out):
            assert snap.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == live.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0], table
    assert 'in the snapshot' in _history_details(out)
    assert r.headers['x-backup-sha256'] == backup._sha256(out)


def test_restore_rejects_corrupt():
    db.add_history('test', 'still here')
    with TestClient(app) as c:
        garbage = c.post('/api/v1/admin/restore', content=b'this is not sqlite' * 100, headers={'X-Restore-Token': _token(c)})
        assert garbage.status_code == 400
        assert garbage.json()['detail']['code'] == 'integrity_check_failed'
        assert 'integrity check' in garbage.json()['detail']['message'].lower()

        # A real database with damaged pages: the header is intact, the content is not.
        good = c.post('/api/v1/admin/backup').content
        damaged = bytearray(good)
        for off in range(4096 + 8, len(damaged), 4096):
            damaged[off:off + 64] = b'\xff' * 64
        r = c.post('/api/v1/admin/restore', content=bytes(damaged), headers={'X-Restore-Token': _token(c)})
        assert r.status_code == 400
        assert r.json()['detail']['code'] == 'integrity_check_failed'
    assert 'still here' in _history_details(settings.db_path)


def test_restore_needs_confirmation_token():
    with TestClient(app) as c:
        snap = c.post('/api/v1/admin/backup').content
        assert c.post('/api/v1/admin/restore', content=snap).json()['detail']['code'] == 'confirmation_required'
        bad = c.post('/api/v1/admin/restore', content=snap, headers={'X-Restore-Token': '9999999999.forged'})
        assert bad.status_code == 400 and bad.json()['detail']['code'] == 'confirmation_required'
    tok = backup.restore_token('u')['token']
    assert backup.check_restore_token(tok, 'u')
    assert not backup.check_restore_token(tok, 'someone-else')
    assert not backup.check_restore_token('1.' + tok.split('.')[1], 'u')


def test_restore_rejects_a_non_bookdoe_database(tmp_path):
    other = tmp_path / 'other.db'
    with contextlib.closing(sqlite3.connect(other)) as conn:
        conn.execute('CREATE TABLE field_locks(k TEXT)')
        conn.commit()
    with TestClient(app) as c:
        r = c.post('/api/v1/admin/restore', content=other.read_bytes(), headers={'X-Restore-Token': _token(c)})
    assert r.status_code == 400 and r.json()['detail']['code'] == 'not_bookdoe'


def test_restore_replaces_database():
    db.add_history('test', 'version A')
    with TestClient(app) as c:
        snapshot_a = c.post('/api/v1/admin/backup').content
        db.execute("DELETE FROM history WHERE event_type='test'")
        db.add_history('test', 'version B')
        assert _history_details(settings.db_path) == {'version B'}

        r = c.post('/api/v1/admin/restore', content=snapshot_a, headers={'X-Restore-Token': _token(c)})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['restored'] is True and body['pre_restore_backup'].startswith('prerestore-')
        # The app keeps serving from the restored data without a restart.
        assert c.get('/health').status_code == 200
    assert _history_details(settings.db_path) == {'version A'}
    with contextlib.closing(db.connect()) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    # The overwritten state is kept as a rollback copy.
    assert _history_details(settings.backup_dir / body['pre_restore_backup']) == {'version B'}


def test_backup_history_lists_newest_n_with_timestamp_and_size(monkeypatch):
    import dataclasses
    import os
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    for i in range(7):
        p = settings.backup_dir / f'bookdoe-2026010{i}T000000Z.db'
        p.write_bytes(b'x' * (100 + i))
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
    with TestClient(app) as c:
        r = c.get('/api/v1/admin/backups')
        assert r.status_code == 200
        items = r.json()['items']
        assert r.json()['limit'] == 5 and len(items) == 5
        assert [x['database'] for x in items] == [f'bookdoe-2026010{i}T000000Z.db' for i in range(6, 1, -1)]
        assert items[0]['size_bytes'] == 106 and items[0]['created_at'].startswith('2023-11-14')

        monkeypatch.setattr(backup, 'settings', dataclasses.replace(settings, backup_history=2))
        assert len(backup.history()) == 2
        made = c.post('/api/v1/admin/backup')
        assert made.status_code == 200
    newest = backup.history()[0]
    assert newest['sha256'] == made.headers['x-backup-sha256'] and newest['size_bytes'] == len(made.content)
