"""Series repair for rows that already exist (issue #911): merge duplicate series rows and link library works the
provider lists in a series but the library never joined (including an authorless orphan twin).

Both passes are idempotent and take ``dry_run`` (the default), which returns the plan and changes nothing.
"""
from __future__ import annotations

import re
from typing import Any

from .. import db
from . import metadata, provider_browse, seriesnorm, workmerge


_EDITION = re.compile(r"\b(edition|adaptation|preview|sampler|excerpt|dramati[sz]ed|abridged|annotated)\b", re.I)


def _is_variant(library_title: str | None, provider_title: str | None) -> bool:
    """A library title carrying an edition/format marker ('Special Anniversary Edition', '[Dramatized Adaptation]') that the
    provider's book title does not carry is a different release, not the series book."""
    return bool(_EDITION.search(library_title or "")) and not _EDITION.search(provider_title or "")


def _name_parts(name: str | None) -> tuple[str, str]:
    n = provider_browse.norm_name(", ".join(reversed([x.strip() for x in (name or "").split(",", 1)])) if "," in (name or "") else name)
    words = n.split()
    return (words[-1], words[0][:1]) if len(words) > 1 else ((words[0], "") if words else ("", ""))


def _scope_series_ids(author_id: str | None, series_id: str | None) -> set[str] | None:
    """Series rows inside the requested scope, or None for the whole library."""
    if not author_id and not series_id:
        return None
    ids = {r["id"] for r in db.all("SELECT id FROM series")}
    if series_id:
        a = db.one("SELECT series_id FROM series_aliases WHERE old_id=?", (series_id,))
        sid = a["series_id"] if a else series_id
        ids = {sid} & ids
    if author_id:
        have = {r["series_id"] for r in db.all(
            """SELECT DISTINCT sm.series_id FROM series_memberships sm JOIN work_contributors wc ON wc.work_id=sm.work_id AND wc.role='author'
               WHERE wc.contributor_id=?""", (author_id,))}
        ids &= have
    return ids


def _author_work_ids(author_id: str | None) -> set[str] | None:
    if not author_id:
        return None
    return {r["work_id"] for r in db.all("SELECT work_id FROM work_contributors WHERE contributor_id=? AND role='author'", (author_id,))}


def _series_authors(series_id: str) -> set[str]:
    rows = db.all(
        """SELECT DISTINCT c.name FROM series_memberships sm JOIN work_contributors wc ON wc.work_id=sm.work_id AND wc.role='author'
           JOIN contributors c ON c.id=wc.contributor_id WHERE sm.series_id=?""", (series_id,))
    return {k for k in (provider_browse.norm_name(r["name"]) for r in rows) if k}


def plan_merge(scope: set[str] | None = None) -> list[dict[str, Any]]:
    """Groups of series rows with the same normalized name and a shared author (a row with no authored books fits any)."""
    rows = db.all(
        """SELECT s.id,s.name,s.metadata_id,s.norm_key,s.created_at,
                  (SELECT COUNT(*) FROM series_memberships m WHERE m.series_id=s.id) n FROM series s ORDER BY s.created_at,s.id""")
    by_key: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        key = r["norm_key"] or seriesnorm.norm_key(r["name"])
        if key:
            by_key.setdefault(key, []).append({**r, "authors": _series_authors(r["id"])})
    out = []
    for key, members in by_key.items():
        clusters: list[list[dict[str, Any]]] = []
        for m in members:
            for c in clusters:
                if any(not m["authors"] or not o["authors"] or m["authors"] & o["authors"] for o in c):
                    c.append(m)
                    break
            else:
                clusters.append([m])
        for c in clusters:
            if len(c) < 2 or (scope is not None and not any(r["id"] in scope for r in c)):
                continue
            keep = max(c, key=lambda r: (r["n"], -r["created_at"]))
            out.append({"name": keep["name"], "keep": keep["id"],
                        "merge": [{"id": r["id"], "metadata_id": r["metadata_id"], "books": r["n"]} for r in c if r is not keep]})
    return out


def merge_duplicates(dry_run: bool = True, scope: set[str] | None = None) -> dict[str, Any]:
    """Fold each duplicate series row into the one with the most books; old ids and provider ids become aliases."""
    plan = plan_merge(scope)
    if dry_run:
        return {"dry_run": True, "plan": plan, "merged": 0}
    merged = 0
    t = db.now()
    with db.tx() as conn:
        for g in plan:
            keep = g["keep"]
            for loser in g["merge"]:
                lid = loser["id"]
                conn.execute(
                    """INSERT INTO series_memberships(work_id,series_id,position)
                       SELECT work_id,?,position FROM series_memberships WHERE series_id=?
                       ON CONFLICT(work_id,series_id) DO UPDATE SET position=COALESCE(series_memberships.position,excluded.position)""",
                    (keep, lid))
                conn.execute("DELETE FROM series_memberships WHERE series_id=?", (lid,))
                conn.execute("UPDATE series_assertions SET series_id=? WHERE series_id=?", (keep, lid))
                if conn.execute("SELECT 1 FROM series_monitors WHERE series_id=?", (keep,)).fetchone():
                    conn.execute("DELETE FROM series_monitors WHERE series_id=?", (lid,))
                else:
                    conn.execute("UPDATE series_monitors SET series_id=? WHERE series_id=?", (keep, lid))
                conn.execute("UPDATE series_aliases SET series_id=? WHERE series_id=?", (keep, lid))
                conn.execute("DELETE FROM series WHERE id=?", (lid,))
                conn.execute("INSERT OR REPLACE INTO series_aliases(old_id,series_id,kind,created_at) VALUES (?,?,'id',?)", (lid, keep, t))
                mid = loser["metadata_id"]
                if mid:
                    conn.execute("INSERT OR REPLACE INTO series_aliases(old_id,series_id,kind,created_at) VALUES (?,?,'metadata_id',?)", (mid, keep, t))
                    conn.execute("UPDATE series SET metadata_id=? WHERE id=? AND metadata_id IS NULL", (mid, keep))
                merged += 1
    return {"dry_run": False, "plan": plan, "merged": merged}


def _library_candidates(book: dict[str, Any], only_works: set[str] | None = None) -> list[dict[str, Any]]:
    """Library works that are this provider book: same title key (a leading article, series-name prefix and subtitle are
    ignored on both sides), and the same author or no author at all. `variant` marks an edition/format release."""
    authors = [c.get("name") for c in book.get("contributors", []) if isinstance(c, dict) and c.get("role", "author") == "author"]
    akeys = [a for a in (provider_browse.author_key(n) for n in authors) if a]
    aparts = {p for p in (_name_parts(n) for n in authors) if p[0]}
    snames = [s.get("name") for s in provider_browse._series_of(book)]
    keys = provider_browse.title_keys(book.get("title"), snames)
    out = []
    for w in db.all("""SELECT w.id,w.title,(SELECT group_concat(c.name,'|') FROM work_contributors wc JOIN contributors c ON c.id=wc.contributor_id
                       WHERE wc.work_id=w.id AND wc.role='author') authors FROM works w"""):
        if not keys & (provider_browse.title_keys(w["title"], snames) | provider_browse.title_keys(w["title"])):
            continue
        raw = [n for n in (w["authors"] or "").split("|") if n]
        names = [provider_browse.author_key(n) for n in raw]
        same = bool(set(names) & set(akeys)) or any(
            p[0] == q[0] and (p[1] == q[1] or not p[1] or not q[1]) for p in (_name_parts(n) for n in raw) for q in aparts)
        if not names or not akeys or same:
            if only_works is not None and names and w["id"] not in only_works:
                continue
            out.append({"id": w["id"], "title": w["title"], "authorless": not names, "variant": _is_variant(w["title"], book.get("title"))})
    return out


def link_orphans(dry_run: bool = True, fetch=None, scope: set[str] | None = None, author_id: str | None = None,
                 merged_into: dict[str, str] | None = None) -> dict[str, Any]:
    """For every series the provider knows, join the library works that are its books but have no membership, then fold
    an authorless twin into the authored work. `fetch` (metadata_id -> provider series) defaults to the provider call."""
    fetch = fetch or metadata.get_series
    links: list[dict[str, Any]] = []
    folds: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    skipped: list[dict[str, Any]] = []
    only_works = _author_work_ids(author_id)
    merged_into = merged_into or {}  # a duplicate row about to be merged: its links land on the surviving row
    seen: set[tuple[str, str]] = set()
    for s in db.all("SELECT id,name,metadata_id FROM series WHERE metadata_id IS NOT NULL ORDER BY name"):
        if scope is not None and s["id"] not in scope:
            continue
        try:
            detail = fetch(s["metadata_id"])
        except Exception as exc:  # one unreachable series does not stop the rest
            errors.append({"series": s["name"], "error": str(exc)})
            continue
        for book in detail.get("works", []):
            cands = _library_candidates(book, only_works)
            if not cands:
                continue
            good = [c for c in cands if not c["variant"]]
            for c in cands:
                if c["variant"]:
                    skipped.append({"series": s["name"], "work_id": c["id"], "title": c["title"], "provider_title": book.get("title"),
                                    "reason": "edition/format variant" + ("" if not good else " (a better match exists)")})
            cands = good
            if not cands:
                continue
            primary = next((c for c in cands if not c["authorless"]), cands[0])
            twins = [c for c in cands if c["id"] != primary["id"] and c["authorless"]]
            target = merged_into.get(s["id"], s["id"])
            if (primary["id"], target) not in seen and not any(
                    db.one("SELECT 1 FROM series_memberships WHERE work_id=? AND series_id=?", (primary["id"], sid))
                    for sid in {s["id"], target} | {k for k, v in merged_into.items() if v == target}):
                seen.add((primary["id"], target))
                links.append({"series_id": target, "series": s["name"], "work_id": primary["id"], "title": primary["title"], "position": book.get("position")})
            folds += [{"keep": primary["id"], "fold": c["id"], "title": c["title"]} for c in twins]
    folds = list({f["fold"]: f for f in folds}.values())
    result: dict[str, Any] = {"dry_run": dry_run, "links": links, "folds": folds, "errors": errors, "skipped": skipped, "linked": 0, "folded": 0, "blocked": []}
    if dry_run:
        return result
    t = db.now()
    with db.tx() as conn:
        for lk in links:
            pos = str(lk["position"]) if lk["position"] not in (None, "") else None
            conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?) ON CONFLICT(work_id,series_id) DO NOTHING",
                         (lk["work_id"], lk["series_id"], pos))
            conn.execute(
                """INSERT INTO series_assertions(id,work_id,series_id,source,raw_value,normalized_name,proposed_position,evidence_type,
                   confidence,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (db.uid(), lk["work_id"], lk["series_id"], "series_heal", lk["series"], lk["series"], pos, "provider_title_match", 0.9, "accepted", t, t))
            result["linked"] += 1
    for f in folds:
        try:
            workmerge.execute(f["keep"], [f["fold"]], confirm_dissimilar=True)
            result["folded"] += 1
        except (workmerge.MergeBlocked, workmerge.BadRequest, workmerge.WorkNotFound) as exc:
            result["blocked"].append({**f, "reason": str(exc)[:300]})
    return result


def heal(dry_run: bool = True, fetch=None, author_id: str | None = None, series_id: str | None = None,
         passes: list[str] | None = None) -> dict[str, Any]:
    """Merge duplicate series rows first (so the links land on the surviving row), then link orphans. `author_id` (a
    contributor id) and `series_id` limit both passes; `passes` (["merge"], ["orphans"]) picks which run."""
    passes = list(passes) if passes else ["merge", "orphans"]
    bad = [p for p in passes if p not in ("merge", "orphans")]
    if bad:
        raise ValueError(f"unknown pass {bad[0]!r}; use 'merge' and/or 'orphans'")
    scope = _scope_series_ids(author_id, series_id)
    out: dict[str, Any] = {"dry_run": dry_run, "scope": {"author_id": author_id, "series_id": series_id}, "passes": passes}
    if "merge" in passes:
        out["merge"] = merge_duplicates(dry_run, scope)
    if "orphans" in passes:
        plan = out["merge"]["plan"] if "merge" in out else []
        into = {m["id"]: g["keep"] for g in plan for m in g["merge"]}
        out["orphans"] = link_orphans(dry_run, fetch, scope, author_id, into)
    return out
