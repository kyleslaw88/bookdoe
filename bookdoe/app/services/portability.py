"""Library metadata export and import (#301): a versioned, portable JSON document.

The export holds rows, not files: works and their contributors, editions, identifiers,
series, tags, media assets and file records, scan runs and candidates, and the
non-secret settings and per-user preferences. Secrets (settings.secret_value, users,
API keys) never leave the server. Import merges (the default), replaces, or reports
what it would do (dry_run) without writing.
"""
from __future__ import annotations

import datetime
import sqlite3
from typing import Any

from .. import __version__, db

SCHEMA_VERSION = 1
MODES = ("merge", "replace", "dry_run")

# Insert order: parents before children. Each entry: primary key columns, natural
# keys (unique columns another server may already hold under a different id; a match
# maps the imported id onto the local one), and foreign keys {column: table}.
TABLES: dict[str, dict[str, Any]] = {
    "contributors": {"pk": ("id",), "natural": (("metadata_id",),), "fk": {}},
    "works": {"pk": ("id",), "natural": (("metadata_id",),), "fk": {}},
    "work_contributors": {"pk": ("work_id", "contributor_id", "role"), "natural": (), "fk": {"work_id": "works", "contributor_id": "contributors"}},
    "editions": {"pk": ("id",), "natural": (("metadata_id",),), "fk": {"work_id": "works"}},
    "series": {"pk": ("id",), "natural": (("metadata_id",),), "fk": {}},
    "series_memberships": {"pk": ("work_id", "series_id"), "natural": (), "fk": {"work_id": "works", "series_id": "series"}},
    "tags": {"pk": ("id",), "natural": (("name",),), "fk": {}},
    "work_tags": {"pk": ("work_id", "tag_id"), "natural": (), "fk": {"work_id": "works", "tag_id": "tags"}},
    "identifiers": {"pk": ("entity_type", "namespace", "value"), "natural": (), "fk": {}},
    "media_assets": {"pk": ("id",), "natural": (("work_id", "kind", "format"),), "fk": {"work_id": "works", "edition_id": "editions"}},
    "media_files": {"pk": ("id",), "natural": (("path",),), "fk": {"asset_id": "media_assets"}},
    "scan_runs": {"pk": ("id",), "natural": (), "fk": {}},
    "scan_candidates": {"pk": ("id",), "natural": (), "fk": {"scan_run_id": "scan_runs", "match_work_id": "works", "match_edition_id": "editions"}},
}
# Set after editions exist: works and editions reference each other.
WORK_PREFERRED = ("preferred_ebook_edition_id", "preferred_audiobook_edition_id")
# Server-local references that are not exported: kept when the target has the row, else NULL.
LOCAL_REFS = {"media_assets": {"profile_id": "profiles", "root_folder_id": "root_folders"}, "scan_runs": {"root_folder_id": "root_folders"}}
IDENTIFIER_ENTITIES = {"work": "works", "edition": "editions", "contributor": "contributors", "series": "series"}


class ImportRejected(ValueError):
    """The document cannot be imported; ``errors`` lists each problem."""

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.errors = errors or []


class _DryRun(Exception):
    pass


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _in(ids: list[str]) -> str:
    return ",".join("?" * len(ids))


def _resolve_collection(conn: sqlite3.Connection, collection: str) -> dict[str, Any]:
    row = conn.execute("SELECT id,name FROM tags WHERE id=?", (collection,)).fetchone() \
        or conn.execute("SELECT id,name FROM tags WHERE name=? COLLATE NOCASE", (collection,)).fetchone()
    if not row:
        raise LookupError(f"collection not found: {collection}")
    return dict(row)


def export_library(*, collection: str | None = None, work_ids: list[str] | None = None) -> dict[str, Any]:
    """The whole library, or only one collection (a tag, by id or name) and/or the given works."""
    with db.session() as conn:
        scope: dict[str, Any] = {"type": "full"}
        if collection is None and not work_ids:
            lib = {t: _rows(conn, f"SELECT * FROM {t} ORDER BY {', '.join(TABLES[t]['pk'])}") for t in TABLES}
            lib["settings"] = _rows(conn, "SELECT key,value_json,updated_at FROM settings ORDER BY key")
            lib["user_preferences"] = _rows(conn, "SELECT u.username,p.prefs_json,p.updated_at FROM user_preferences p "
                                                  "JOIN users u ON u.id=p.user_id ORDER BY u.username")
        else:
            ids: set[str] = set()
            if collection is not None:
                tag = _resolve_collection(conn, collection)
                scope = {"type": "collection", "collection": tag}
                ids |= {r[0] for r in conn.execute("SELECT work_id FROM work_tags WHERE tag_id=?", (tag["id"],))}
            if work_ids:
                found = {r[0] for r in conn.execute(f"SELECT id FROM works WHERE id IN ({_in(work_ids)})", tuple(work_ids))}
                missing = sorted(set(work_ids) - found)
                if missing:
                    raise LookupError(f"works not found: {', '.join(missing)}")
                ids |= found
                scope = {**scope, "type": "works" if collection is None else "collection", "work_ids": sorted(found)}
            lib = _subset(conn, sorted(ids))
        return {
            "schema_version": SCHEMA_VERSION,
            "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "generator": f"bookdoe {__version__}",
            "scope": scope,
            "library": lib,
        }


def _subset(conn: sqlite3.Connection, w: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Only rows reachable from the works ``w``, so the subset is self-contained."""
    def by(table: str, col: str, ids: list[str], order: str = "1") -> list[dict[str, Any]]:
        return _rows(conn, f"SELECT * FROM {table} WHERE {col} IN ({_in(ids)}) ORDER BY {order}", tuple(ids)) if ids else []

    lib: dict[str, list[dict[str, Any]]] = {}
    lib["works"] = by("works", "id", w, "id")
    lib["work_contributors"] = by("work_contributors", "work_id", w, "work_id,contributor_id,role")
    lib["contributors"] = by("contributors", "id", sorted({r["contributor_id"] for r in lib["work_contributors"]}), "id")
    lib["editions"] = by("editions", "work_id", w, "id")
    lib["series_memberships"] = by("series_memberships", "work_id", w, "work_id,series_id")
    lib["series"] = by("series", "id", sorted({r["series_id"] for r in lib["series_memberships"]}), "id")
    lib["work_tags"] = by("work_tags", "work_id", w, "work_id,tag_id")
    lib["tags"] = by("tags", "id", sorted({r["tag_id"] for r in lib["work_tags"]}), "id")
    lib["media_assets"] = by("media_assets", "work_id", w, "id")
    lib["media_files"] = by("media_files", "asset_id", [r["id"] for r in lib["media_assets"]], "id")
    lib["identifiers"] = []
    for etype, table in IDENTIFIER_ENTITIES.items():
        ids = [r["id"] for r in lib.get(table, [])]
        lib["identifiers"] += [r for r in by("identifiers", "entity_id", ids, "entity_type,namespace,value") if r["entity_type"] == etype]
    cands = by("scan_candidates", "match_work_id", w, "id")
    edition_ids = {r["id"] for r in lib["editions"]}
    for c in cands:  # a candidate may point at an edition of a work outside the subset
        if c["match_edition_id"] not in edition_ids:
            c["match_edition_id"] = None
    lib["scan_candidates"] = cands
    lib["scan_runs"] = by("scan_runs", "id", sorted({r["scan_run_id"] for r in cands}), "id")
    return {t: lib[t] for t in TABLES}


# --- import -------------------------------------------------------------------------

def _validate_document(doc: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(doc, dict):
        raise ImportRejected("export must be a JSON object")
    version = doc.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ImportRejected(f"unsupported schema_version {version!r}; this server reads {SCHEMA_VERSION}")
    lib = doc.get("library")
    if not isinstance(lib, dict):
        raise ImportRejected("'library' must be an object")
    errors = []
    for name, rows in lib.items():
        if name not in TABLES and name not in ("settings", "user_preferences"):
            errors.append({"table": name, "error": "unknown table"})
        elif not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            errors.append({"table": name, "error": "must be a list of objects"})
    for name in TABLES:
        for i, row in enumerate(lib.get(name) or []):
            if isinstance(row, dict) and any(row.get(k) in (None, "") for k in TABLES[name]["pk"]):
                errors.append({"table": name, "index": i, "error": f"missing key {'/'.join(TABLES[name]['pk'])}"})
    if errors:
        raise ImportRejected("export is malformed", errors)
    return lib


def _key(row: dict[str, Any], cols: tuple[str, ...]) -> tuple:
    return tuple(row.get(c) for c in cols)


def _check_references(conn: sqlite3.Connection, lib: dict[str, list[dict[str, Any]]], replace: bool) -> list[dict[str, Any]]:
    """Orphans: a reference that is neither in the document nor (when merging) in the database."""
    in_doc = {t: {r.get("id") for r in lib.get(t) or []} for t in TABLES}

    def exists(table: str, ref: Any) -> bool:
        if ref in in_doc[table]:
            return True
        return not replace and conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (ref,)).fetchone() is not None

    errors = []
    for table, spec in TABLES.items():
        refs = dict(spec["fk"])
        if table == "works":
            refs.update({c: "editions" for c in WORK_PREFERRED})
        for row in lib.get(table) or []:
            for col, target in refs.items():
                ref = row.get(col)
                if ref is not None and not exists(target, ref):
                    errors.append({"table": table, "key": _key(row, spec["pk"]), "field": col,
                                   "error": f"references missing {target} {ref}"})
            if table == "identifiers":
                target = IDENTIFIER_ENTITIES.get(row.get("entity_type"))
                if target and not exists(target, row.get("entity_id")):
                    errors.append({"table": table, "key": _key(row, spec["pk"]), "field": "entity_id",
                                   "error": f"references missing {target} {row.get('entity_id')}"})
    return errors


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _clear(conn: sqlite3.Connection) -> dict[str, int]:
    """Replace mode: remove the library rows the export format covers (cascades follow)."""
    deleted = {}
    for table in reversed(list(TABLES)):
        # The system 'kids' tag gates what kids may see; an imported one maps onto it by name.
        where = " WHERE kind<>'system'" if table == "tags" else ""
        deleted[table] = conn.execute(f"DELETE FROM {table}{where}").rowcount
    return deleted


def _apply(conn: sqlite3.Connection, lib: dict[str, list[dict[str, Any]]], mode: str) -> dict[str, Any]:
    report: dict[str, Any] = {"tables": {}, "warnings": []}
    idmap: dict[str, dict[Any, Any]] = {t: {} for t in TABLES}
    if mode == "replace":
        report["deleted"] = _clear(conn)
    for table, spec in TABLES.items():
        cols = _columns(conn, table)
        counts = {"create": 0, "update": 0, "skip": 0}
        dropped: set[str] = set()
        for src in lib.get(table) or []:
            row = {k: v for k, v in src.items() if k in cols}
            dropped |= set(src) - set(cols)
            for col, target in spec["fk"].items():
                if row.get(col) in idmap[target]:
                    row[col] = idmap[target][row[col]]
            if table == "identifiers":
                target = IDENTIFIER_ENTITIES.get(row.get("entity_type"))
                if target and row.get("entity_id") in idmap[target]:
                    row["entity_id"] = idmap[target][row["entity_id"]]
            if table == "works":
                for c in WORK_PREFERRED:
                    row.pop(c, None)
            for col, target in LOCAL_REFS.get(table, {}).items():
                if row.get(col) is not None and not conn.execute(f"SELECT 1 FROM {target} WHERE id=?", (row[col],)).fetchone():
                    report["warnings"].append(f"{table} {row.get('id')}: {col} {row[col]} is not on this server, cleared")
                    row[col] = None
            pk = _key(row, spec["pk"])
            where = " AND ".join(f"{c}=?" for c in spec["pk"])
            if conn.execute(f"SELECT 1 FROM {table} WHERE {where}", pk).fetchone():
                counts["skip"] += 1
                continue
            local = None
            for nat in spec["natural"]:
                if all(row.get(c) is not None for c in nat):
                    local = conn.execute(f"SELECT id FROM {table} WHERE " + " AND ".join(f"{c}=?" for c in nat), _key(row, nat)).fetchone()
                    if local:
                        break
            if local:
                idmap[table][row["id"]] = local[0]
                counts["skip"] += 1
                continue
            try:
                conn.execute(f"INSERT INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
            except sqlite3.IntegrityError as exc:
                raise ImportRejected("import failed", [{"table": table, "key": pk, "error": str(exc)}]) from exc
            counts["create"] += 1
        if dropped:
            report["warnings"].append(f"{table}: ignored unknown columns {', '.join(sorted(dropped))}")
        report["tables"][table] = counts
    for src in lib.get("works") or []:
        prefs = {c: idmap["editions"].get(src.get(c), src.get(c)) for c in WORK_PREFERRED if src.get(c)}
        wid = idmap["works"].get(src["id"], src["id"])
        for col, eid in prefs.items():
            conn.execute(f"UPDATE works SET {col}=? WHERE id=? AND {col} IS NULL", (eid, wid))
    report["tables"]["settings"] = _apply_settings(conn, lib.get("settings") or [], mode)
    report["tables"]["user_preferences"] = _apply_prefs(conn, lib.get("user_preferences") or [], mode, report["warnings"])
    return report


def _apply_settings(conn: sqlite3.Connection, rows: list[dict[str, Any]], mode: str) -> dict[str, int]:
    """Never touches secret_value: merge adds missing keys, replace also overwrites the value of existing ones."""
    counts = {"create": 0, "update": 0, "skip": 0}
    for r in rows:
        key = r.get("key")
        if not key:
            continue
        cur = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        if cur is None:
            conn.execute("INSERT INTO settings(key,value_json,updated_at) VALUES (?,?,?)", (key, r.get("value_json"), r.get("updated_at") or db.now()))
            counts["create"] += 1
        elif mode == "replace" and cur[0] != r.get("value_json"):
            conn.execute("UPDATE settings SET value_json=?,updated_at=? WHERE key=?", (r.get("value_json"), db.now(), key))
            counts["update"] += 1
        else:
            counts["skip"] += 1
    return counts


def _apply_prefs(conn: sqlite3.Connection, rows: list[dict[str, Any]], mode: str, warnings: list[str]) -> dict[str, int]:
    """Preferences travel by username: user ids differ between servers and accounts are not exported."""
    counts = {"create": 0, "update": 0, "skip": 0}
    for r in rows:
        user = conn.execute("SELECT id FROM users WHERE username=?", (r.get("username"),)).fetchone()
        if not user:
            warnings.append(f"user_preferences: no user {r.get('username')!r} on this server, skipped")
            counts["skip"] += 1
            continue
        cur = conn.execute("SELECT prefs_json FROM user_preferences WHERE user_id=?", (user[0],)).fetchone()
        prefs = r.get("prefs_json") or "{}"
        if cur is None:
            conn.execute("INSERT INTO user_preferences(user_id,prefs_json,updated_at) VALUES (?,?,?)", (user[0], prefs, r.get("updated_at") or db.now()))
            counts["create"] += 1
        elif mode == "replace" and cur[0] != prefs:
            conn.execute("UPDATE user_preferences SET prefs_json=?,updated_at=? WHERE user_id=?", (prefs, db.now(), user[0]))
            counts["update"] += 1
        else:
            counts["skip"] += 1
    return counts


def import_library(doc: Any, mode: str = "merge") -> dict[str, Any]:
    """Validate and import an export. dry_run runs the merge and rolls it back, so its report is exact."""
    if mode not in MODES:
        raise ImportRejected(f"mode must be one of {', '.join(MODES)}")
    lib = _validate_document(doc)
    out: dict[str, Any] = {"mode": mode, "schema_version": SCHEMA_VERSION}
    try:
        with db.tx() as conn:
            errors = _check_references(conn, lib, replace=mode == "replace")
            if errors:
                if mode != "dry_run":
                    raise ImportRejected("export has orphaned records", errors)
                out.update(valid=False, errors=errors, tables={}, warnings=[])
                raise _DryRun
            out.update(valid=True, errors=[], **_apply(conn, lib, "merge" if mode == "dry_run" else mode))
            if mode == "dry_run":
                raise _DryRun
    except _DryRun:
        out["written"] = False
        return out
    out["written"] = True
    created = sum(c["create"] + c["update"] for c in out["tables"].values())
    db.add_history("library-import", f"Library import ({mode}): {created} rows written", data={"tables": out["tables"]})
    return out
