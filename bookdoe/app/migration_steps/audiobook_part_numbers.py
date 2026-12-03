"""Step 50: part numbers of adopted multi-file audiobooks from their track tags (issue #849).

One-off, idempotent backfill: an audiobook asset whose files all have a NULL part_number and distinct track tags 1..N gets
part_number = track. An asset with any part number already set is left alone, so a rerun changes nothing.
"""
from __future__ import annotations

import sqlite3

from ..migrations import register
from ..services import tracks


@register(50)
def _migrate_audiobook_part_numbers(conn: sqlite3.Connection) -> dict[str, int]:
    assets = [r["asset_id"] for r in conn.execute(
        "SELECT f.asset_id FROM media_files f JOIN media_assets a ON a.id=f.asset_id "
        "WHERE a.kind='audiobook' AND f.missing=0 GROUP BY f.asset_id HAVING COUNT(*)>1 AND COUNT(f.part_number)=0").fetchall()]
    files = sum(tracks.assign_part_numbers(conn, a) for a in assets)
    return {"assets_checked": len(assets), "files_numbered": files}
