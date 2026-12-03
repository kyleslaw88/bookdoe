"""Step 49: drop appended other-language sections from stored work descriptions.

Open Library appends e.g. ``----------\n###German-language description:`` sections to a description; ingest
now cuts them (services/descriptions.py) and this step cleans rows stored earlier. A work whose description
field is locked (a manual edit) is left alone. Idempotent: a clean description does not change.
"""
from __future__ import annotations

import sqlite3

from ..migrations import _columns, register
from ..services import descriptions, observations


@register(49)
def _migrate_description_languages(conn: sqlite3.Connection) -> dict[str, int]:
    if "description" not in _columns(conn, "works"):
        return {"descriptions_cleaned": 0}
    cleaned = 0
    rows = conn.execute("SELECT id,description FROM works WHERE description LIKE '%-language description%'").fetchall()
    for r in rows:
        new = descriptions.strip_foreign_sections(r["description"])
        if new == r["description"] or observations.is_locked(conn, "work", r["id"], "description"):
            continue
        conn.execute("UPDATE works SET description=? WHERE id=?", (new, r["id"]))
        cleaned += 1
    return {"descriptions_cleaned": cleaned}
