"""Notification inbox for library events: scan completion, matches, maintenance alerts (P5-30, issue #302).

One global inbox (no per-user rows): the events are library-wide and read by administrators.
Producers call ``create``; passing ``conn`` writes inside the caller's transaction so the
notification commits or rolls back with the event it reports.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db

TYPES = ("scan_complete", "match_found", "maintenance_alert", "import_error")
SEVERITIES = ("info", "warning", "error")

# A first maintenance run over a large library can open thousands of issues; past this many
# per detector run, the rest are rolled up into one notification instead of one each.
MAINTENANCE_ALERT_CAP = 25


def create(type: str, severity: str, title: str, body: str = "", *, related_entity_type: str | None = None,
           related_entity_id: str | None = None, conn: sqlite3.Connection | None = None, at: float | None = None) -> str:
    """Store one unread notification and return its id; ``at`` stamps it with the event's own time."""
    if type not in TYPES:
        raise ValueError(f"Unknown notification type: {type}")
    if severity not in SEVERITIES:
        raise ValueError(f"Unknown notification severity: {severity}")
    nid = db.uid()
    row = (nid, type, severity, title, body, related_entity_type, related_entity_id, at if at is not None else db.now())
    sql = ("INSERT INTO notifications(id,type,severity,title,body,related_entity_type,related_entity_id,read,created_at) "
           "VALUES (?,?,?,?,?,?,?,0,?)")
    if conn is not None:
        conn.execute(sql, row)
    else:
        with db.tx() as c:
            c.execute(sql, row)
    return nid


def _present(row: dict[str, Any]) -> dict[str, Any]:
    row["read"] = bool(row["read"])
    return row


def list_notifications(*, type: str | None = None, severity: str | None = None, read: bool | None = None,
                       limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Newest first, filtered by type, severity and read state; ``unread`` counts the whole inbox."""
    where, params = [], []
    if type:
        where.append("type=?")
        params.append(type)
    if severity:
        where.append("severity=?")
        params.append(severity)
    if read is not None:
        where.append("read=?")
        params.append(int(read))
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    total = db.one(f"SELECT COUNT(*) n FROM notifications{clause}", tuple(params))["n"]  # nosec B608
    items = db.all(f"SELECT * FROM notifications{clause} ORDER BY created_at DESC,id LIMIT ? OFFSET ?",  # nosec B608
                   tuple(params + [limit, offset]))
    unread = db.one("SELECT COUNT(*) n FROM notifications WHERE read=0")["n"]
    return {"items": [_present(x) for x in items], "total": total, "unread": unread, "limit": limit, "offset": offset}


def mark_read(notification_id: str) -> dict[str, Any] | None:
    """Mark one notification read; None when it does not exist."""
    with db.tx() as conn:
        conn.execute("UPDATE notifications SET read=1 WHERE id=?", (notification_id,))
    row = db.one("SELECT * FROM notifications WHERE id=?", (notification_id,))
    return _present(row) if row else None


def clear_read() -> int:
    """Delete every read notification; unread ones stay. Returns how many went."""
    with db.tx() as conn:
        return conn.execute("DELETE FROM notifications WHERE read=1").rowcount


def scan_complete(root: dict[str, Any], summary: dict[str, Any], *, run_id: str | None = None) -> str:
    """The scan_complete notification for one finished root scan."""
    errors = int(summary.get("errors") or 0)
    if "files_seen" in summary:
        body = f"{summary['files_seen']} files scanned, {summary.get('matched', 0)} matches found, {errors} errors"
    else:  # a podcast library scan reports shows and episodes, not files
        body = (f"{summary.get('shows', 0)} shows, {summary.get('episodes_added', 0)} episodes added, "
                f"{summary.get('episodes_updated', 0)} updated, {summary.get('skipped', 0)} skipped")
    return create("scan_complete", "warning" if errors else "info", f"Scan of {root['name']} complete", body,
                  related_entity_type="scan_run" if run_id else "root_folder", related_entity_id=run_id or root["id"])


def match_found(work_id: str, *, edition_id: str | None = None, source: str, detail: str = "") -> str:
    """The match_found notification for a candidate that became (part of) a Work."""
    work = db.one("SELECT title FROM works WHERE id=?", (work_id,))
    title = work["title"] if work else work_id
    parts = [f"Work: {title}"]
    if edition_id:
        ed = db.one("SELECT title FROM editions WHERE id=?", (edition_id,))
        parts.append(f"Edition: {ed['title'] if ed and ed['title'] else edition_id}")
    if detail:
        parts.append(detail)
    return create("match_found", "info", f"{source}: {title}", "\n".join(parts),
                  related_entity_type="work", related_entity_id=work_id)
