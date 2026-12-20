"""Step 56: sign-ins of third-party players through the compatibility API (issue #211).

One row is one sign-in of one player app (an Audiobookshelf client today, `api` 'abs'): a short-lived access token and
a refresh token, both stored only as SHA-256, like api_keys and devices. ``session_version`` is the account's version
at sign-in, so a password change or demotion ends it; ``api_key_id`` is set when the sign-in used an API key as its
password, so revoking that key ends it too. Rows are revoked, never deleted, so the list keeps its history. Additive
and idempotent.
"""
from __future__ import annotations

import sqlite3

from ..migrations import _fail, _table_exists, register, register_validation


@register(56)
def _migrate_compat_tokens(conn: sqlite3.Connection) -> dict[str, int]:
    existed = _table_exists(conn, "compat_tokens")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS compat_tokens ("
        "id TEXT PRIMARY KEY, "
        "user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "api TEXT NOT NULL, client TEXT, login_method TEXT NOT NULL, "
        "api_key_id TEXT REFERENCES api_keys(id) ON DELETE CASCADE, "
        "access_hash TEXT UNIQUE NOT NULL, refresh_hash TEXT UNIQUE NOT NULL, "
        "access_expires_at REAL NOT NULL, refresh_expires_at REAL NOT NULL, "
        "session_version INTEGER NOT NULL, "
        "created_at REAL NOT NULL, last_used_at REAL, revoked_at REAL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_compat_tokens_user ON compat_tokens(user_id,revoked_at)")
    return {"tables_created": int(not existed), "already_applied": int(existed)}


@register_validation(56)
def _validate_compat_tokens(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "compat_tokens"):
        _fail("compat_tokens is missing")
