"""Merge contributor rows that are one person under variant names.

'NATHAN DYLAN GOODWIN', 'Mr Nathan Dylan Goodwin' and 'Nathan Goodwin' are matched by a
normalized name (case, accents, punctuation, honorifics, middle names). `plan` is the dry
run and only reads; `apply` performs it and is idempotent. Works, the author monitor and
identifiers move to the survivor, and the old ids (and OpenReads ids) are kept in
``contributor_aliases`` so links, bookmarks and provider ids keep resolving.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from .. import db

_HONORIFICS = {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "professor", "sir", "dame", "lord", "lady", "rev", "fr", "hon"}
# A broader monitor policy outranks a narrower one when two monitors must become one.
_POLICY_RANK = {"all": 3, "latest": 2, "future": 1, "none": 0}


def normalize_name(name: str | None) -> list[str]:
    """Name tokens with case, accents, punctuation and a leading honorific folded away."""
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    words = [w for w in re.split(r"[^a-z0-9]+", text) if w]
    while words and words[0] in _HONORIFICS:
        words.pop(0)
    return words


def _middles_compatible(a: list[str], b: list[str]) -> bool:
    """No middle name on one side, or the shorter list matches the longer in order by word or initial."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    i = 0
    for m in short:
        while i < len(long_) and not (long_[i] == m or (len(m) == 1 and long_[i][0] == m) or (len(long_[i]) == 1 and m[0] == long_[i])):
            i += 1
        if i == len(long_):
            return False
        i += 1
    return True


def _display_rank(name: str) -> tuple:
    """Lower is a nicer name to keep: mixed case, no honorific, more words."""
    first = (name.split() or [""])[0]
    return (name.isupper(), not normalize_name(first), -len(normalize_name(name)), name)


def resolve_contributor_id(ident: str, conn=None) -> str:
    """The surviving contributor id for an id or OpenReads id that may have been merged away."""
    q = "SELECT contributor_id FROM contributor_aliases WHERE old_id=?"
    row = conn.execute(q, (ident,)).fetchone() if conn is not None else db.one(q, (ident,))
    return row["contributor_id"] if row else ident


def plan() -> list[dict[str, Any]]:
    """Groups of contributors that are one person: the survivor, the rows to fold in, and
    same-name clusters left alone because their middle names differ (probably another author)."""
    rows = db.all(
        """SELECT c.id,c.name,c.metadata_id,c.created_at,
                  (SELECT COUNT(*) FROM work_contributors wc WHERE wc.contributor_id=c.id) works,
                  (SELECT policy FROM author_monitors am WHERE am.contributor_id=c.id) policy
           FROM contributors c"""
    )
    buckets: dict[tuple[str, str], list] = {}
    for r in rows:
        toks = normalize_name(r["name"])
        if len(toks) >= 2:
            buckets.setdefault((toks[0], toks[-1]), []).append((toks[1:-1], r))
    out = []
    for members in buckets.values():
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
            # Keep the row the library already points at: monitored, then provider-linked, then most works.
            survivor = max(recs, key=lambda r: (r["policy"] is not None, r["metadata_id"] is not None, r["works"], -r["created_at"]))
            out.append({
                "name": min((r["name"] for r in recs), key=_display_rank),
                "survivor": survivor["id"],
                "survivor_works": survivor["works"],
                "merge": [{"id": r["id"], "name": r["name"], "works": r["works"], "policy": r["policy"]} for r in recs if r["id"] != survivor["id"]],
                "not_merged": [[r["name"] for _, r in c] for c in clusters if c is not cl],
            })
    out.sort(key=lambda g: g["name"].lower())
    return out


def _fold(conn, survivor: str, loser: str) -> None:
    conn.execute("UPDATE OR IGNORE work_contributors SET contributor_id=? WHERE contributor_id=?", (survivor, loser))
    conn.execute("DELETE FROM work_contributors WHERE contributor_id=?", (loser,))
    # One monitor: the survivor's stays; the loser's wins only if the survivor has none or a narrower policy.
    lm = conn.execute("SELECT * FROM author_monitors WHERE contributor_id=?", (loser,)).fetchone()
    sm = conn.execute("SELECT * FROM author_monitors WHERE contributor_id=?", (survivor,)).fetchone()
    if lm and not sm:
        conn.execute("UPDATE author_monitors SET contributor_id=? WHERE contributor_id=?", (survivor, loser))
    elif lm and _POLICY_RANK[lm["policy"]] > _POLICY_RANK[sm["policy"]]:
        conn.execute(
            "UPDATE author_monitors SET policy=?,ebook=MAX(ebook,?),audiobook=MAX(audiobook,?) WHERE contributor_id=?",
            (lm["policy"], lm["ebook"], lm["audiobook"], survivor))
    conn.execute("DELETE FROM author_monitors WHERE contributor_id=?", (loser,))
    conn.execute("UPDATE identifiers SET entity_id=? WHERE entity_type='contributor' AND entity_id=?", (survivor, loser))
    conn.execute("UPDATE contributor_aliases SET contributor_id=? WHERE contributor_id=?", (survivor, loser))
    row = conn.execute("SELECT metadata_id,image_url FROM contributors WHERE id=?", (loser,)).fetchone()
    t = db.now()
    conn.execute("INSERT OR REPLACE INTO contributor_aliases(old_id,contributor_id,kind,created_at) VALUES (?,?, 'id', ?)", (loser, survivor, t))
    if row["metadata_id"]:
        conn.execute("INSERT OR REPLACE INTO contributor_aliases(old_id,contributor_id,kind,created_at) VALUES (?,?, 'metadata_id', ?)",
                     (row["metadata_id"], survivor, t))
    conn.execute("DELETE FROM contributors WHERE id=?", (loser,))
    conn.execute("UPDATE contributors SET image_url=COALESCE(image_url,?) WHERE id=?", (row["image_url"], survivor))
    if row["metadata_id"]:
        conn.execute("UPDATE contributors SET metadata_id=? WHERE id=? AND metadata_id IS NULL", (row["metadata_id"], survivor))


def apply(groups: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Merge what `plan` found; returns the groups acted on (empty once everything is unified)."""
    groups = plan() if groups is None else groups
    if not groups:
        return []
    with db.tx() as conn:
        for g in groups:
            for m in g["merge"]:
                if conn.execute("SELECT 1 FROM contributors WHERE id=?", (m["id"],)).fetchone():
                    _fold(conn, g["survivor"], m["id"])
            conn.execute("UPDATE contributors SET name=?,sort_name=?,updated_at=? WHERE id=?",
                         (g["name"], _sort_name(g["name"]), db.now(), g["survivor"]))
    return groups


def _sort_name(name: str) -> str:
    parts = name.split()
    return f"{parts[-1]}, {' '.join(parts[:-1])}" if len(parts) > 1 else name


def format_plan(groups: list[dict[str, Any]]) -> str:
    if not groups:
        return "nothing to merge"
    lines = []
    for g in groups:
        lines.append(f"{g['name']}: keep {g['survivor']} ({g['survivor_works']} works)")
        for m in g["merge"]:
            lines.append(f"    fold in {m['id']} {m['name']!r} ({m['works']} works, monitor {m['policy'] or 'none'})")
        for c in g["not_merged"]:
            lines.append(f"    NOT merged (different middle name): {c}")
    return "\n".join(lines)
