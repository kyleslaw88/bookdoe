"""Player-side Monitor author, Monitor series and Get whole series (#859 C).

The provider decides which books exist; the library only decides what is skipped (owned or
already requested). Adults act directly through the same monitor code the Management UI
uses. A kid, or an adult under the 'approve' household policy, only ever files ordinary
requests, so approvals stay in charge; a kid is capped per action.
"""
from __future__ import annotations

import logging
from typing import Any

from .. import auth, db
from . import family, metadata, monitoring, provider_browse, seriesnorm
from . import series as series_service

log = logging.getLogger(__name__)

KID_CAP = 10


def _needs_approval(user: dict[str, Any]) -> bool:
    kind = auth.account_type(user)
    return kind == "kid" or (kind == "adult" and family.adult_policy() == "approve")


def request_books(user: dict[str, Any], books: list[dict[str, Any]], kinds: list[str]) -> dict[str, Any]:
    """One request per provider book that is neither owned (in these kinds) nor already requested."""
    kinds = family._kinds(kinds)
    cap = KID_CAP if auth.account_type(user) == "kid" else None
    requested: list[str] = []
    skipped = held_back = 0
    failed: list[str] = []
    for b in books:
        if not b.get("metadata_id"):  # a library book the provider does not know: nothing to request
            continue
        if b["state"] == "requested" or (b["state"] == "owned" and set(kinds) <= set(b.get("owned_kinds") or [])):
            skipped += 1
            continue
        if cap is not None and len(requested) >= cap:
            held_back += 1
            continue
        try:
            family.submit(user, metadata_id=b["metadata_id"], title=b["title"], author=", ".join(b.get("authors") or []) or None, kinds=kinds)
            requested.append(b["metadata_id"])
        except family.DuplicateRequest:  # an open request raced in; nothing to add
            skipped += 1
        except ValueError as exc:  # a real failure: counted apart so the page does not call it "already had"
            log.warning("request for %s (%s) failed: %s", b.get("title"), b["metadata_id"], exc)
            failed.append(b["title"])
    return {"requested": len(requested), "skipped": skipped, "failed": len(failed), "failed_titles": failed[:10], "held_back": held_back, "cap": cap,
            "pending_approval": _needs_approval(user)}


def request_all_series(user: dict[str, Any], ident: str, kinds: list[str]) -> dict[str, Any]:
    page = provider_browse.series_page(ident, user)
    return {**request_books(user, page["books"], kinds), "series": page["name"]}


def _local_author(mid: str, name: str | None) -> str:
    row = db.one("SELECT id FROM contributors WHERE metadata_id=?", (mid,))
    if not row:
        row = db.one("SELECT contributor_id id FROM contributor_aliases WHERE old_id=?", (mid,))
    if row:
        return row["id"]
    cid, t = db.uid(), db.now()
    with db.tx() as conn:
        cid = db.adopt_unlinked_contributor(conn, name or "") or cid
        conn.execute(
            """INSERT INTO contributors(id,metadata_id,name,sort_name,created_at,updated_at) VALUES (?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET metadata_id=COALESCE(contributors.metadata_id,excluded.metadata_id),updated_at=excluded.updated_at""",
            (cid, mid, name or "Unknown", metadata._person_sort(name or ""), t, t))
    return cid


def monitor_author(user: dict[str, Any], ident: str, *, policy: str, kinds: list[str]) -> dict[str, Any]:
    if policy not in ("all", "future", "latest"):
        raise ValueError("policy must be all, future or latest")
    kinds = family._kinds(kinds)
    page = provider_browse.author_page(ident, user, limit=None)
    if _needs_approval(user):
        # A monitor would bypass the approver; the author's missing books are requested instead.
        return {"mode": "requests", "author": page["name"], **request_books(user, page["books"], kinds)}
    cid = _local_author(page["metadata_id"], page["name"])
    monitoring.set_author_monitor(cid, policy=policy, ebook="ebook" in kinds, audiobook="audiobook" in kinds)
    refresh: dict[str, Any] | str
    try:
        refresh = monitoring.refresh_author(cid)
    except Exception as exc:  # monitor is stored; the scheduled refresh retries
        refresh = f"Monitoring is on; the first refresh failed: {exc}"
    return {"mode": "monitor", "author": page["name"], "policy": policy, "refresh": refresh}


def monitor_series(user: dict[str, Any], ident: str, *, kinds: list[str]) -> dict[str, Any]:
    kinds = family._kinds(kinds)
    page = provider_browse.series_page(ident, user)
    if _needs_approval(user):
        return {"mode": "requests", "series": page["name"], **request_books(user, page["books"], kinds)}
    mid = page["metadata_id"]
    detail = metadata.get_series(mid)
    sid = (db.one("SELECT id FROM series WHERE metadata_id=?", (mid,)) or {}).get("id")
    for w in detail.get("works", []):
        if not db.one("SELECT id FROM works WHERE metadata_id=?", (w["id"],)):
            metadata.upsert_work(w, monitored=False)
        sid = sid or (db.one("SELECT id FROM series WHERE metadata_id=?", (mid,)) or {}).get("id")
    if not sid:
        t = db.now()
        sid = db.uid()
        with db.tx() as conn:
            conn.execute("INSERT INTO series(id,metadata_id,name,sort_name,norm_key,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                         (sid, mid, page["name"], page["name"], seriesnorm.norm_key(page["name"]) or page["name"].lower(), t, t))
    with db.tx() as conn:  # the provider's order is the membership, whatever the work row's own series links say
        for w in detail.get("works", []):
            wid = conn.execute("SELECT id FROM works WHERE metadata_id=?", (w["id"],)).fetchone()
            if wid:
                conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?) ON CONFLICT(work_id,series_id) DO NOTHING",
                             (wid["id"], sid, w.get("position")))
    pol = {"ebook_policy": "all" if "ebook" in kinds else "none", "audiobook_policy": "all" if "audiobook" in kinds else "none"}
    series_service.set_series_monitor(sid, **pol)
    return {"mode": "monitor", "series": page["name"], "books": len(detail.get("works", []))}
