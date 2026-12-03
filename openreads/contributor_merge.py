"""Merge variant contributor records of one person ('NATHAN DYLAN GOODWIN', 'Mr Nathan
Dylan Goodwin', 'Nathan Goodwin') into one survivor.

`plan()` only reads and is the dry run; `apply()` performs the plan and is idempotent
(a second run finds nothing left to merge). Works, identifiers and metadata move to the
survivor, the old ids stay behind as rows in `v2_contributor_aliases`, and the legacy
author rows are aliased so Readarr-side ids keep resolving.

Run on the host: `python contributor_merge.py` prints the dry run, `--apply` merges.
"""
from __future__ import annotations

import re
import sys
import time

import aliases
import db as legacy

_SCHEMA = """
CREATE TABLE IF NOT EXISTS v2_contributor_aliases (
    old_id TEXT PRIMARY KEY,
    canonical_id TEXT NOT NULL,
    merged_at REAL NOT NULL
);
"""


def ensure_schema(conn) -> None:
    conn.executescript(_SCHEMA)


def resolve_contributor_id(conn, contributor_id: str) -> str:
    """Follow the alias table from a merged-away id to the survivor."""
    seen = set()
    while contributor_id not in seen:
        seen.add(contributor_id)
        row = conn.execute("SELECT canonical_id FROM v2_contributor_aliases WHERE old_id=?", (contributor_id,)).fetchone()
        if not row:
            break
        contributor_id = row["canonical_id"]
    return contributor_id


def _middles_compatible(a: list[str], b: list[str]) -> bool:
    """No middle name on one side, or every middle of the shorter list matches the
    longer one's in order by full word or initial. 'dylan' ~ [], 'd' ~ 'dylan', but
    'dylan' !~ 'james'."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if not short:
        return True
    i = 0
    for m in short:
        while i < len(long_) and not (long_[i] == m or (len(m) == 1 and long_[i][0] == m) or (len(long_[i]) == 1 and m[0] == long_[i])):
            i += 1
        if i == len(long_):
            return False
        i += 1
    return True


_JOINERS = re.compile(r"[&;/+,]|\s(?:and|with|und|et)\s", re.I)


def _is_joined(name: str) -> bool:
    """'Clark & Lieber', 'Holm, Mathew', 'England and Wales. Parliament': several people
    or a body in one string, never folded into a single person."""
    return bool(_JOINERS.search(name or ""))


def _display_rank(name: str):
    """Lower is a nicer name to keep: mixed case, no honorific, more words."""
    words = (name or "").split()
    honorific = bool(words) and aliases.normalize_name(words[0]) == "" 
    return (name.isupper(), honorific, -len(aliases.normalize_name(name).split()), name)


def plan(conn=None) -> list[dict]:
    """Groups of contributors that are one person. Each group lists the survivor and the
    ones to fold in; `skipped` lists same first/last name pairs left alone because their
    middle names differ (a probable different author)."""
    own = conn is None
    if own:
        conn = legacy.get_conn()
    try:
        rows = conn.execute(
            """SELECT c.id,c.name,c.description,c.created_at,
                      (SELECT COUNT(*) FROM v2_work_contributors wc WHERE wc.contributor_id=c.id) AS works
               FROM v2_contributors c"""
        ).fetchall()
    finally:
        if own:
            conn.close()
    buckets: dict[tuple, list] = {}
    for r in rows:
        if _is_joined(r["name"]):
            continue
        toks = aliases.normalize_name(r["name"]).split()
        if len(toks) < 2:
            continue
        buckets.setdefault((toks[0], toks[-1]), []).append((toks[1:-1], dict(r)))
    groups = []
    for (first, last), members in buckets.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda m: (-len(m[0]), -m[1]["works"], m[1]["created_at"]))
        clusters: list[list] = []
        for mids, rec in members:
            for cl in clusters:
                if all(_middles_compatible(mids, other) for other, _ in cl):
                    cl.append((mids, rec))
                    break
            else:
                clusters.append([(mids, rec)])
        for cl in clusters:
            if len(cl) < 2:
                continue
            recs = [r for _, r in cl]
            survivor = max(recs, key=lambda r: (r["works"], bool(r["description"]), -r["created_at"]))
            best_name = min((r["name"] for r in recs), key=_display_rank)
            groups.append({
                "name": best_name,
                "survivor": survivor["id"],
                "merge": [{"id": r["id"], "name": r["name"], "works": r["works"]} for r in recs if r["id"] != survivor["id"]],
                "survivor_works": survivor["works"],
                "other_clusters": [[r["name"] for _, r in c] for c in clusters if c is not cl],
            })
    groups.sort(key=lambda g: g["name"].lower())
    return groups


def _merge_one(conn, survivor: str, loser: str) -> None:
    conn.execute(
        "UPDATE OR IGNORE v2_work_contributors SET contributor_id=? WHERE contributor_id=?", (survivor, loser))
    conn.execute("DELETE FROM v2_work_contributors WHERE contributor_id=?", (loser,))
    conn.execute(
        "UPDATE v2_identifiers SET entity_id=? WHERE entity_type='contributor' AND entity_id=?", (survivor, loser))
    conn.execute(
        "UPDATE v2_metadata_observations SET entity_id=? WHERE entity_type='contributor' AND entity_id=?",
        (survivor, loser))
    conn.execute("DELETE FROM v2_metadata_decisions WHERE entity_type='contributor' AND entity_id=?", (loser,))
    s = conn.execute("SELECT description,image_url FROM v2_contributors WHERE id=?", (survivor,)).fetchone()
    l = conn.execute("SELECT description,image_url FROM v2_contributors WHERE id=?", (loser,)).fetchone()
    conn.execute(
        "UPDATE v2_contributors SET description=COALESCE(description,?), image_url=COALESCE(image_url,?) WHERE id=?",
        (l["description"], l["image_url"], survivor))
    # legacy author ids: point them at the survivor's OL key
    surv_keys = [r["ol_key"] for r in conn.execute(
        """SELECT a.ol_key FROM v2_legacy_map m JOIN authors a ON a.id=m.legacy_id
           WHERE m.entity_type='contributor' AND m.canonical_id=?""", (survivor,))]
    for r in conn.execute(
            """SELECT a.ol_key FROM v2_legacy_map m JOIN authors a ON a.id=m.legacy_id
               WHERE m.entity_type='contributor' AND m.canonical_id=?""", (loser,)).fetchall():
        if surv_keys:
            conn.execute("INSERT OR REPLACE INTO author_name_aliases (dup, canon) VALUES (?, ?)", (r["ol_key"], surv_keys[0]))
            aliases.register(r["ol_key"], surv_keys[0])
    conn.execute("DELETE FROM v2_legacy_map WHERE entity_type='contributor' AND canonical_id=?", (loser,))
    conn.execute("UPDATE v2_contributor_aliases SET canonical_id=? WHERE canonical_id=?", (survivor, loser))
    conn.execute(
        "INSERT OR REPLACE INTO v2_contributor_aliases(old_id,canonical_id,merged_at) VALUES (?,?,?)",
        (loser, survivor, time.time()))
    conn.execute("DELETE FROM v2_contributors WHERE id=?", (loser,))


def apply(groups: list[dict] | None = None) -> list[dict]:
    """Perform the merge; returns the groups acted on (empty when already unified)."""
    with legacy._lock, legacy.get_conn() as conn:
        ensure_schema(conn)
        groups = plan(conn) if groups is None else groups
        for g in groups:
            for m in g["merge"]:
                if conn.execute("SELECT 1 FROM v2_contributors WHERE id=?", (m["id"],)).fetchone():
                    _merge_one(conn, g["survivor"], m["id"])
            conn.execute("UPDATE v2_contributors SET name=?,updated_at=? WHERE id=?", (g["name"], time.time(), g["survivor"]))
            for r in conn.execute(
                    "SELECT legacy_id FROM v2_legacy_map WHERE entity_type='contributor' AND canonical_id=?",
                    (g["survivor"],)).fetchall():
                conn.execute("UPDATE authors SET name=? WHERE id=?", (g["name"], r["legacy_id"]))
    legacy.apply_author_aliases()
    return groups


def format_plan(groups: list[dict]) -> str:
    if not groups:
        return "nothing to merge"
    lines = []
    for g in groups:
        lines.append(f"{g['name']}: keep {g['survivor']} ({g['survivor_works']} works)")
        for m in g["merge"]:
            lines.append(f"    fold in {m['id']} {m['name']!r} ({m['works']} works)")
        for c in g["other_clusters"]:
            lines.append(f"    NOT merged (different middle name): {c}")
    return "\n".join(lines)


if __name__ == "__main__":
    import v2db
    legacy.init_db()
    v2db.init_db()
    with legacy.get_conn() as c:
        ensure_schema(c)
    found = plan()
    print(format_plan(found))
    if "--apply" in sys.argv:
        apply(found)
        print(f"merged {sum(len(g['merge']) for g in found)} records")
    else:
        print("dry run; pass --apply to merge")
