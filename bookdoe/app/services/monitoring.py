from __future__ import annotations

from datetime import date, datetime
from typing import Any

from .. import db
from ..config import settings
from . import authormerge, metadata


# Roles browsable through the authors endpoints (Part XXII). Monitor/refresh stay
# author-only; a role other than 'author' only lists and details contributors.
BROWSE_ROLES = ("author", "narrator", "editor", "translator", "illustrator")


def list_authors(role: str = "author", q: str | None = None) -> list[dict[str, Any]]:
    # Server-side name filter (matches the client-side substring filter it replaces).
    where, params = "", []
    if q and q.strip():
        where = "WHERE c.name LIKE ? ESCAPE '\\'"
        params = [db.like_pattern(q.strip())]
    if role != "author":
        # Unlike the author listing (every contributor row), only people who hold the role.
        return db.all(
            f"""SELECT c.*,NULL policy,NULL monitor_ebook,NULL monitor_audiobook,NULL monitor_started_at,
                      NULL last_refresh_at,NULL last_error,
                      COUNT(DISTINCT wc.work_id) work_count,
                      COUNT(DISTINCT CASE WHEN a.kind='audiobook' AND a.status='owned' THEN a.work_id END) owned_audio,
                      COUNT(DISTINCT CASE WHEN a.kind='ebook' AND a.status='owned' THEN a.work_id END) owned_ebooks,
                      COUNT(DISTINCT CASE WHEN a.status='owned' THEN a.work_id END) owned_works
               FROM contributors c
               JOIN work_contributors wc ON wc.contributor_id=c.id AND wc.role=?
               LEFT JOIN media_assets a ON a.work_id=wc.work_id
               {where}
               GROUP BY c.id ORDER BY COALESCE(c.sort_name,c.name)""",  # nosec B608
            (role, *params),
        )
    rows = db.all(
        f"""SELECT c.*,am.policy,am.ebook monitor_ebook,am.audiobook monitor_audiobook,am.started_at monitor_started_at,
                  am.last_refresh_at,am.last_error,
                  COUNT(DISTINCT wc.work_id) work_count,
                  COUNT(DISTINCT CASE WHEN a.kind='audiobook' AND a.status='owned' THEN a.work_id END) owned_audio,
                  COUNT(DISTINCT CASE WHEN a.kind='ebook' AND a.status='owned' THEN a.work_id END) owned_ebooks,
                  COUNT(DISTINCT CASE WHEN a.status='owned' THEN a.work_id END) owned_works
           FROM contributors c
           LEFT JOIN author_monitors am ON am.contributor_id=c.id
           LEFT JOIN work_contributors wc ON wc.contributor_id=c.id AND wc.role='author'
           LEFT JOIN media_assets a ON a.work_id=wc.work_id
           {where}
           GROUP BY c.id ORDER BY COALESCE(c.sort_name,c.name)""",  # nosec B608
        tuple(params),
    )
    return rows


def author_detail(contributor_id: str, role: str = "author") -> dict[str, Any] | None:
    contributor_id = authormerge.resolve_contributor_id(contributor_id)
    a = db.one("SELECT c.*,am.policy,am.ebook monitor_ebook,am.audiobook monitor_audiobook,am.started_at monitor_started_at,am.last_refresh_at,am.last_error FROM contributors c LEFT JOIN author_monitors am ON am.contributor_id=c.id WHERE c.id=?", (contributor_id,))
    if not a:
        return None
    if role != "author":
        for k in ("policy", "monitor_ebook", "monitor_audiobook", "monitor_started_at", "last_refresh_at", "last_error"):
            a[k] = None
    elif a["policy"] is not None:
        f = db.one("SELECT languages,series_only FROM author_monitors WHERE contributor_id=?", (contributor_id,))
        a["monitor_languages"], a["monitor_series_only"] = f["languages"], f["series_only"]
    a["works"] = db.all(
        """SELECT w.id,w.title,w.cover_url,w.first_publish_date,w.monitored,w.metadata_status
           FROM work_contributors wc JOIN works w ON w.id=wc.work_id
           WHERE wc.contributor_id=? AND wc.role=? ORDER BY w.first_publish_date DESC,w.sort_title,w.title""",
        (contributor_id, role),
    )
    for w in a["works"]:
        w["assets"] = db.all("SELECT id,kind,format,status,monitored FROM media_assets WHERE work_id=? AND derived_from_asset_id IS NULL ORDER BY kind", (w["id"],))
    return a


_LANG_CODES = {
    "eng": "en", "english": "en", "spa": "es", "spanish": "es", "fre": "fr", "fra": "fr", "french": "fr",
    "ger": "de", "deu": "de", "german": "de", "ita": "it", "italian": "it", "por": "pt", "portuguese": "pt",
    "dut": "nl", "nld": "nl", "dutch": "nl", "rus": "ru", "russian": "ru", "jpn": "ja", "japanese": "ja",
    "chi": "zh", "zho": "zh", "chinese": "zh", "swe": "sv", "swedish": "sv", "nor": "no", "dan": "da",
    "fin": "fi", "pol": "pl", "lat": "la", "wel": "cy", "cym": "cy", "gle": "ga",
}


def norm_language(value: Any) -> str:
    """'eng', 'en-GB' and 'English' all give 'en'; empty when unknown."""
    v = str(value or "").strip().lower().replace("_", "-")
    if v.startswith("/languages/"):
        v = v.rsplit("/", 1)[-1]
    return _LANG_CODES.get(v) or _LANG_CODES.get(v.split("-")[0]) or v.split("-")[0]


def parse_languages(value: Any) -> list[str]:
    """Stored 'en,fr' (or a list) as normalized codes; an empty list means any language."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    return sorted({c for c in (norm_language(i) for i in items) if c})


def _language_ok(allowed: list[str], languages: list[Any]) -> bool:
    """Unknown language passes; otherwise at least one known language must be allowed."""
    if not allowed:
        return True
    known = {norm_language(x) for x in languages if norm_language(x)}
    return not known or bool(known & set(allowed))


def _passes_filters(monitor: dict[str, Any], *, languages: list[Any], has_series: bool) -> bool:
    if monitor.get("series_only") and not has_series:
        return False
    return _language_ok(parse_languages(monitor.get("languages", "en")), languages)


def _provider_work_filter_args(mw: dict[str, Any]) -> dict[str, Any]:
    langs = [mw.get("primary_language")] if mw.get("primary_language") else [e.get("language") for e in mw.get("editions") or []]
    return {"languages": langs, "has_series": bool(mw.get("series"))}


def author_has_series(contributor_id: str) -> bool:
    return bool(db.one(
        """SELECT 1 FROM work_contributors wc JOIN series_memberships sm ON sm.work_id=wc.work_id
           WHERE wc.contributor_id=? AND wc.role='author' LIMIT 1""", (contributor_id,)))


def set_author_monitor(contributor_id: str, *, policy: str, ebook: bool, audiobook: bool,
                       languages: list[str] | None = None, series_only: bool | None = None) -> None:
    """`languages` None means English; an empty list means any. `series_only` None means on when the
    author has series data (so a local-history one-off is not wanted), off otherwise."""
    if policy not in {"all", "future", "latest", "none"}:
        raise ValueError("Invalid author monitor policy")
    contributor_id = authormerge.resolve_contributor_id(contributor_id)
    if not db.one("SELECT id FROM contributors WHERE id=?", (contributor_id,)):
        raise ValueError("Contributor not found")
    langs = ",".join(parse_languages(["en"] if languages is None else languages))
    only = author_has_series(contributor_id) if series_only is None else series_only
    with db.tx() as conn:
        conn.execute(
            """INSERT INTO author_monitors(contributor_id,policy,ebook,audiobook,started_at,languages,series_only)
               VALUES (?,?,?,?,?,?,?) ON CONFLICT(contributor_id) DO UPDATE SET policy=excluded.policy,ebook=excluded.ebook,
               audiobook=excluded.audiobook,languages=excluded.languages,series_only=excluded.series_only""",
            (contributor_id, policy, int(ebook), int(audiobook), db.now(), langs, int(only)),
        )


def prune_unwanted(contributor_id: str, *, dry_run: bool = True, work_ids: list[str] | None = None) -> dict[str, Any]:
    """Un-want this author's works that the monitor's language / series filters exclude, plus any
    `work_ids` named explicitly. Only slots nobody owns are touched. Dry run lists them."""
    contributor_id = authormerge.resolve_contributor_id(contributor_id)
    monitor = db.one("SELECT * FROM author_monitors WHERE contributor_id=?", (contributor_id,))
    if not monitor:
        raise ValueError("Author is not monitored")
    extra = set(work_ids or [])
    picked = []
    for w in db.all(
        """SELECT w.id,w.title,w.primary_language,w.monitored FROM work_contributors wc JOIN works w ON w.id=wc.work_id
           WHERE wc.contributor_id=? AND wc.role='author'""", (contributor_id,)):
        wanted = w["monitored"] or db.one(
            "SELECT 1 FROM media_assets WHERE work_id=? AND (monitored=1 OR has_acquisition_intent=1) AND status!='owned'", (w["id"],))
        if not wanted:
            continue
        langs = [w["primary_language"]] if w["primary_language"] else [
            e["language"] for e in db.all("SELECT language FROM editions WHERE work_id=?", (w["id"],))]
        has_series = bool(db.one("SELECT 1 FROM series_memberships WHERE work_id=?", (w["id"],)))
        if w["id"] in extra or not _passes_filters(monitor, languages=langs, has_series=has_series):
            picked.append({"id": w["id"], "title": w["title"]})
    if not dry_run:
        with db.tx() as conn:
            for w in picked:
                conn.execute("UPDATE works SET monitored=0,updated_at=? WHERE id=?", (db.now(), w["id"]))
                conn.execute(
                    "UPDATE media_assets SET monitored=0,has_acquisition_intent=0," + STATUS_ON_INTENT + ",updated_at=? "  # nosec B608
                    "WHERE work_id=? AND status!='owned' AND derived_from_asset_id IS NULL",
                    (0, db.now(), w["id"]),
                )
    return {"dry_run": dry_run, "unwanted": picked}


def explain_error(exc: Exception) -> str:
    """The error text with the host that failed: a bare "[Errno -2] Name or service not known" names nothing.
    A provider 5xx carries the provider's own detail (it may be the provider that failed to resolve its upstream)."""
    import httpx
    from urllib.parse import urlsplit
    text = str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        body = (exc.response.text or "").strip()[:300]
        host = urlsplit(str(exc.request.url)).netloc
        return f"{text} (from {host}{': ' + body if body else ''})"
    if isinstance(exc, httpx.RequestError):
        host = urlsplit(str(exc.request.url)).netloc if getattr(exc, "_request", None) else urlsplit(settings.openreads_url).netloc
        return f"{text or type(exc).__name__} (could not reach {host})"
    if isinstance(exc, OSError) and "Name or service not known" in text:
        return f"{text} (while contacting {urlsplit(settings.openreads_url).netloc})"
    return text


def refresh_author(contributor_id: str) -> dict[str, Any]:
    contributor_id = authormerge.resolve_contributor_id(contributor_id)
    monitor = db.one("SELECT * FROM author_monitors WHERE contributor_id=?", (contributor_id,))
    contributor = db.one("SELECT * FROM contributors WHERE id=?", (contributor_id,))
    if not monitor or not contributor or not contributor.get("metadata_id"):
        raise ValueError("Author is not mapped to OpenReads or is not monitored")
    prior_refresh = monitor.get("last_refresh_at")
    try:
        works = metadata.contributor_works(contributor["metadata_id"], refresh=True)
        added = monitored = 0
        candidates = []
        for mw in works:
            existing = db.one("SELECT id FROM works WHERE metadata_id=?", (mw["id"],))
            should_add = _policy_select(monitor, mw, is_new=existing is None, prior_refresh=prior_refresh)
            if not _passes_filters(monitor, **_provider_work_filter_args(mw)):
                # Foreign-language editions and (series-only) one-offs are neither added nor wanted.
                should_add = False
                if not existing:
                    continue
            if not existing and not should_add and monitor["policy"] != "all":
                continue
            wid = metadata.upsert_work(mw, monitored=should_add or bool(existing))
            if not existing:
                added += 1
            _apply_asset_monitoring(wid, monitor, should_add)
            if should_add:
                monitored += 1
            candidates.append(wid)
        with db.tx() as conn:
            conn.execute("UPDATE author_monitors SET last_refresh_at=?,last_error=NULL WHERE contributor_id=?", (db.now(), contributor_id))
        return {"author": contributor["name"], "discovered": len(works), "added": added, "monitored": monitored}
    except Exception as exc:
        with db.tx() as conn:
            conn.execute("UPDATE author_monitors SET last_error=? WHERE contributor_id=?", (explain_error(exc), contributor_id))
        raise


def refresh_all_authors(limit: int = 20) -> dict[str, Any]:
    rows = db.all("SELECT contributor_id FROM author_monitors WHERE policy!='none' ORDER BY COALESCE(last_refresh_at,0) LIMIT ?", (limit,))
    ok, errors = [], []
    for row in rows:
        try:
            ok.append(refresh_author(row["contributor_id"]))
        except Exception as exc:
            errors.append({"contributor_id": row["contributor_id"], "error": str(exc)})
    return {"refreshed": len(ok), "results": ok, "errors": errors}


def _policy_select(monitor: dict[str, Any], mw: dict[str, Any], *, is_new: bool, prior_refresh: float | None) -> bool:
    policy = monitor["policy"]
    if policy == "none":
        return False
    if policy == "all":
        return True
    if policy == "latest":
        # Caller receives works newest-first from OpenReads; exact top-N selection
        # is handled conservatively by date. Anything in the current/next year is monitored.
        year = _year(mw.get("first_publish_date"))
        return bool(year and year >= date.today().year - 1)
    # Future policy: on initial adoption only genuinely future-dated works are
    # selected. On later refreshes, a newly appearing metadata work is considered
    # a new discovery even if its provider date is incomplete.
    if prior_refresh and is_new:
        return True
    year = _year(mw.get("first_publish_date"))
    return bool(year and year >= date.today().year)


def _year(value: Any) -> int | None:
    import re
    m = re.search(r"\b(19|20)\d{2}\b", str(value or ""))
    return int(m.group()) if m else None


# Kept identical to main.STATUS_ON_INTENT and series.STATUS_ON_INTENT: a slot is
# 'missing' exactly while something wants it, and 'none' otherwise.
STATUS_ON_INTENT = "status=CASE WHEN status='owned' THEN status WHEN ?=1 THEN 'missing' ELSE 'none' END"


def _apply_asset_monitoring(work_id: str, monitor: dict[str, Any], should_monitor: bool) -> None:
    with db.tx() as conn:
        conn.execute("UPDATE works SET monitored=?,updated_at=? WHERE id=?", (int(should_monitor), db.now(), work_id))
        for kind, enabled in (("ebook", bool(monitor["ebook"])), ("audiobook", bool(monitor["audiobook"]))):
            # A Follow policy electing to acquire this medium is acquisition intent;
            # without setting it the asset could never reach the Wanted list.
            want = int(should_monitor and enabled)
            conn.execute(
                "UPDATE media_assets SET monitored=?,has_acquisition_intent=?," + STATUS_ON_INTENT + ",updated_at=? WHERE work_id=? AND kind=? AND derived_from_asset_id IS NULL",  # nosec B608
                (want, want, want, db.now(), work_id, kind),
            )
