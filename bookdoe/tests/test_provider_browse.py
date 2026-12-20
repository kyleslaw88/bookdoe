"""Search groups (authors, series, books), paging, and author/series pages (#859 B).

The provider decides what exists; the library only annotates. Every test here has a
library that knows nothing about the author, series or book it looks up."""
from app import db
from app.services import family, metadata

from test_family_controls import families, local_mode  # noqa: F401  (fixtures)
import helpers

P = "/api/player/v1"
AUTHOR = {"id": "c-nd", "name": "Nathan Dylan Goodwin", "work_count": 3}


def _works():
    def w(i, title, pos=None):
        return {"id": f"w-{i}", "title": title, "first_publish_date": str(2015 + i), "contributors": [{"name": AUTHOR["name"], "role": "author"}],
                "series": [{"id": "s-fg", "name": "Forensic Genealogist", "position": pos}] if pos else []}
    return [w(1, "Hiding the Past", "1"), w(2, "The Lost Fortune", "2"), w(3, "Orange Lilies", None)]


def _provider(monkeypatch, books_calls=None):
    monkeypatch.setattr(metadata, "search_contributors", lambda q, limit=10: [AUTHOR])
    monkeypatch.setattr(metadata, "search_series", lambda q, limit=10: [{"id": "s-fg", "name": "Forensic Genealogist", "work_count": 2}])
    monkeypatch.setattr(metadata, "get_contributor", lambda mid, refresh=False, hydrate=True: {"id": mid, "name": AUTHOR["name"]})
    monkeypatch.setattr(metadata, "contributor_works", lambda mid, refresh=False, hydrate=True: _works())
    monkeypatch.setattr(metadata, "get_series", lambda mid: {"id": mid, "name": "Forensic Genealogist", "works": [{**x, "position": x["series"][0]["position"]} for x in _works()[:2]]})

    def search(q, limit=20, offset=0):
        if books_calls is not None:
            books_calls.append((q, limit, offset))
        return [{"id": f"b-{offset + i}", "title": f"{q} {offset + i}", "authors": [AUTHOR["name"]]} for i in range(limit)]
    monkeypatch.setattr(family.metadata, "search", search)


def test_search_returns_author_series_and_book_groups_when_the_library_has_none(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    found = pat.get(f"{P}/requests/search?q=goodwin&limit=3").json()
    assert found["in_library"] == []
    assert [a["name"] for a in found["authors"]] == [AUTHOR["name"]] and found["authors"][0]["library_id"] is None
    assert [s["name"] for s in found["series"]] == ["Forensic Genealogist"]
    assert len(found["books"]) == 3 and found["external"] == found["books"]


def test_books_page_through_the_provider(families, monkeypatch):
    calls = []
    _provider(monkeypatch, calls)
    pat, _ = families["s"]["pat"]
    first = pat.get(f"{P}/requests/search?q=dylan&limit=5").json()
    second = pat.get(f"{P}/requests/search?q=dylan&limit=5&offset=5").json()
    assert [b["metadata_id"] for b in first["books"]] == [f"b-{i}" for i in range(5)]
    assert [b["metadata_id"] for b in second["books"]] == [f"b-{i}" for i in range(5, 10)]
    assert calls == [("dylan", 5, 0), ("dylan", 5, 5)]


def test_author_page_lists_the_whole_bibliography_and_marks_library_state(families, monkeypatch):
    _provider(monkeypatch)
    pat, ph = families["s"]["pat"]
    page = pat.get(f"{P}/authors/c-nd").json()
    assert [b["title"] for b in page["books"]] == ["Hiding the Past", "The Lost Fortune", "Orange Lilies"]
    assert {b["state"] for b in page["books"]} == {"missing"} and page["monitor"] is None
    assert [s["name"] for s in page["series"]] == ["Forensic Genealogist"]
    # Own one and request another: only the annotation changes, the list does not shrink.
    wid = metadata_work(monkeypatch, "w-1")
    helpers.own(wid)
    r = pat.post(f"{P}/requests", json={"metadata_id": "w-3", "title": "Orange Lilies", "author": AUTHOR["name"]}, headers=ph)
    assert r.status_code == 201, r.text
    page = pat.get(f"{P}/authors/c-nd").json()
    assert {b["title"]: b["state"] for b in page["books"]} == {"Hiding the Past": "owned", "The Lost Fortune": "missing", "Orange Lilies": "requested"}


def metadata_work(monkeypatch, mid):
    from app.services import migration
    wid = migration._find_or_create_stub({"title": "Hiding the Past", "author": AUTHOR["name"], "identifiers": {}})
    with db.tx() as conn:
        conn.execute("UPDATE works SET metadata_id=? WHERE id=?", (mid, wid))
    return wid


def test_series_page_is_ordered_by_provider_position_with_no_library_series(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    page = pat.get(f"{P}/series/s-fg").json()
    assert page["library_id"] is None and page["name"] == "Forensic Genealogist"
    assert [(b["position"], b["title"]) for b in page["books"]] == [("1", "Hiding the Past"), ("2", "The Lost Fortune")]


def test_provider_down_degrades_search_and_fails_pages_cleanly(families, monkeypatch):
    _provider(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("down")
    for name in ("search_contributors", "search_series", "contributor_works"):
        monkeypatch.setattr(metadata, name, boom)
    pat, _ = families["s"]["pat"]
    found = pat.get(f"{P}/requests/search?q=goodwin&limit=2").json()
    assert found["authors"] == [] and found["series"] == [] and len(found["books"]) == 2
    assert pat.get(f"{P}/authors/c-nd").status_code == 502


def test_kids_without_external_search_get_nothing_external(families, monkeypatch):
    _provider(monkeypatch)
    owen, _ = families["s"]["owen"]
    monkeypatch.setattr(family, "kid_external_search", lambda: False)
    found = owen.get(f"{P}/requests/search?q=goodwin").json()
    assert found["books"] == [] and found["authors"] == [] and found["series"] == []
    assert owen.get(f"{P}/authors/c-nd").status_code == 403
    assert owen.get(f"{P}/series/s-fg").status_code == 403


# ---------- C: Monitor author, Get whole series ----------
def _own_upsert(monkeypatch):
    """The test upsert makes a stub work per provider record; the library has nothing else."""
    from app.services import migration

    def up(meta, monitored=True):
        wid = migration._find_or_create_stub({"title": meta["title"], "author": AUTHOR["name"], "identifiers": {}})
        with db.tx() as conn:
            conn.execute("UPDATE works SET metadata_id=? WHERE id=?", (meta["id"], wid))
        metadata._ensure_assets(wid)
        return wid
    monkeypatch.setattr(metadata, "upsert_work", up)
    monkeypatch.setattr(metadata, "get_work", lambda mid: next(w for w in _works() if w["id"] == mid))


def _requests(user_id):
    return db.all("SELECT metadata_id,status FROM requests WHERE user_id=? ORDER BY metadata_id", (user_id,))


def test_get_whole_series_requests_each_missing_book_once(families, monkeypatch):
    _provider(monkeypatch); _own_upsert(monkeypatch)
    pat, ph = families["s"]["pat"]
    uid = families["ids"]["pat"]
    helpers.own(metadata_work(monkeypatch, "w-1"))
    r = pat.post(f"{P}/series/s-fg/request-all", json={"kinds": ["ebook"]}, headers=ph)
    assert r.status_code == 200, r.text
    assert (r.json()["requested"], r.json()["skipped"]) == (1, 1)
    assert [(x["metadata_id"], x["status"]) for x in _requests(uid)] == [("w-2", "approved")]
    again = pat.post(f"{P}/series/s-fg/request-all", json={"kinds": ["ebook"]}, headers=ph).json()
    assert (again["requested"], again["skipped"]) == (0, 2) and len(_requests(uid)) == 1
    page = pat.get(f"{P}/series/s-fg").json()
    assert {b["title"]: b["state"] for b in page["books"]}["The Lost Fortune"] in ("requested", "in_library")


def test_kid_request_all_is_pending_and_capped_at_ten(families, monkeypatch):
    _provider(monkeypatch); _own_upsert(monkeypatch)
    many = [{"id": f"k-{i}", "title": f"Book {i}", "contributors": [{"name": AUTHOR["name"], "role": "author"}], "position": str(i)} for i in range(25)]
    monkeypatch.setattr(metadata, "get_series", lambda mid: {"id": mid, "name": "Big", "works": many})
    owen, oh = families["s"]["owen"]
    r = owen.post(f"{P}/series/s-big/request-all", json={"kinds": ["ebook"]}, headers=oh).json()
    assert (r["requested"], r["held_back"], r["cap"], r["pending_approval"]) == (10, 15, 10, True)
    assert {x["status"] for x in _requests(families["ids"]["owen"])} == {"pending"}
    again = owen.post(f"{P}/series/s-big/request-all", json={"kinds": ["ebook"]}, headers=oh).json()
    assert (again["requested"], again["skipped"], again["held_back"]) == (10, 10, 5)  # next ten, no duplicates
    assert len(_requests(families["ids"]["owen"])) == 20


def test_kid_without_external_search_cannot_follow(families, monkeypatch):
    _provider(monkeypatch)
    monkeypatch.setattr(family, "kid_external_search", lambda: False)
    owen, oh = families["s"]["owen"]
    assert owen.post(f"{P}/series/s-fg/request-all", json={}, headers=oh).status_code == 403
    assert owen.post(f"{P}/authors/c-nd/monitor", json={}, headers=oh).status_code == 403


def test_adult_monitors_an_author_the_library_never_saw(families, monkeypatch):
    _provider(monkeypatch); _own_upsert(monkeypatch)
    refreshed = []
    from app.services import monitoring
    monkeypatch.setattr(monitoring, "refresh_author", lambda cid: refreshed.append(cid) or {"discovered": 3})
    pat, ph = families["s"]["pat"]
    assert db.one("SELECT id FROM contributors WHERE metadata_id='c-nd'") is None
    r = pat.post(f"{P}/authors/c-nd/monitor", json={"kinds": ["ebook", "audiobook"], "policy": "all"}, headers=ph)
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "monitor"
    cid = db.one("SELECT id FROM contributors WHERE metadata_id='c-nd'")["id"]
    mon = db.one("SELECT * FROM author_monitors WHERE contributor_id=?", (cid,))
    assert (mon["policy"], mon["ebook"], mon["audiobook"]) == ("all", 1, 1) and refreshed == [cid]
    assert pat.get(f"{P}/authors/c-nd").json()["monitor"] == {"policy": "all", "ebook": True, "audiobook": True}
    assert pat.post(f"{P}/authors/c-nd/monitor", json={"policy": "future"}, headers=ph).status_code == 200
    assert db.one("SELECT COUNT(*) n FROM author_monitors")["n"] == 1


def test_kid_monitor_author_files_capped_requests_not_a_monitor(families, monkeypatch):
    _provider(monkeypatch); _own_upsert(monkeypatch)
    owen, oh = families["s"]["owen"]
    r = owen.post(f"{P}/authors/c-nd/monitor", json={"kinds": ["ebook"]}, headers=oh).json()
    assert r["mode"] == "requests" and r["requested"] == 3 and r["pending_approval"]
    assert db.one("SELECT COUNT(*) n FROM author_monitors")["n"] == 0


def test_adult_monitors_a_series_the_library_never_saw(families, monkeypatch):
    _provider(monkeypatch); _own_upsert(monkeypatch)
    pat, ph = families["s"]["pat"]
    assert db.one("SELECT id FROM series WHERE metadata_id='s-fg'") is None
    r = pat.post(f"{P}/series/s-fg/monitor", json={"kinds": ["ebook"]}, headers=ph)
    assert r.status_code == 200, r.text
    sid = db.one("SELECT id FROM series WHERE metadata_id='s-fg'")["id"]
    assert db.one("SELECT ebook_policy,audiobook_policy FROM series_monitors WHERE series_id=?", (sid,)) == {"ebook_policy": "all", "audiobook_policy": "none"}
    assert db.one("SELECT COUNT(*) n FROM series_memberships WHERE series_id=?", (sid,))["n"] == 2
    assert db.one("SELECT COUNT(*) n FROM media_assets WHERE has_acquisition_intent=1 AND kind='ebook'")["n"] == 2
    assert pat.get(f"{P}/series/s-fg").json()["monitor"]["ebook"] is True


def test_author_and_series_groups_never_send_a_provider_limit_above_30(families, monkeypatch):
    sent = []
    _provider(monkeypatch)
    monkeypatch.setattr(metadata, "search_contributors", lambda q, limit=10: sent.append(("a", limit)) or [AUTHOR])
    monkeypatch.setattr(metadata, "search_series", lambda q, limit=10: sent.append(("s", limit)) or [{"id": "s-1", "name": "Forensic Genealogist"}])
    pat, _ = families["s"]["pat"]
    page1 = pat.get(f"{P}/requests/search?q=goodwin&limit=12&offset=0").json()
    page3 = pat.get(f"{P}/requests/search?q=goodwin&limit=12&offset=24").json()
    assert sent == [("a", 12), ("s", 12)]
    assert page1["authors"] and page1["series"]
    assert page3["authors"] == [] and page3["series"] == [] and not page3.get("errors")
    big = pat.get(f"{P}/requests/search?q=goodwin&limit=50").json()
    assert max(n for _, n in sent) <= 30


def test_variant_author_records_show_as_one_author_with_the_union_of_books(families, monkeypatch):
    """Open Library lists 'Nathan Dylan Goodwin', 'NATHAN DYLAN GOODWIN' and 'Mr Nathan Dylan Goodwin' (#863)."""
    _provider(monkeypatch)
    monkeypatch.setattr(metadata, "search_contributors", lambda q, limit=10: [
        AUTHOR, {"id": "c-up", "name": "NATHAN DYLAN GOODWIN", "work_count": 1}, {"id": "c-mr", "name": "Mr Nathan Dylan Goodwin", "work_count": 1}])
    works = _works() + [{"id": "w-9", "title": "hiding the past", "contributors": [], "series": []},
                        {"id": "w-8", "title": "The Missing Man", "contributors": [], "series": []}]
    monkeypatch.setattr(metadata, "contributor_works", lambda mid, refresh=False: works)
    pat, _ = families["s"]["pat"]
    found = pat.get(f"{P}/requests/search?q=goodwin&limit=3").json()
    assert [a["name"] for a in found["authors"]] == [AUTHOR["name"]]
    page = pat.get(f"{P}/authors/c-nd").json()
    assert [b["title"] for b in page["books"]] == ["Hiding the Past", "The Lost Fortune", "Orange Lilies", "The Missing Man"]


# ---------- #872 A: a library book with no provider id still counts as owned ----------
def _plain_owned(title, author):
    from app.services import migration
    wid = migration._find_or_create_stub({"title": title, "author": author, "identifiers": {}})
    helpers.own(wid)
    with db.tx() as conn:
        assert conn.execute("SELECT metadata_id FROM works WHERE id=?", (wid,)).fetchone()[0] is None
    return wid


def test_author_page_marks_owned_book_without_metadata_id(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    wid = _plain_owned("hiding the past: a forensic genealogy mystery", "Goodwin, Nathan Dylan")
    page = pat.get(f"{P}/authors/c-nd").json()
    st = {b["title"]: (b["state"], b["work_id"]) for b in page["books"]}
    assert st["Hiding the Past"] == ("owned", wid)
    assert st["The Lost Fortune"][0] == "missing"


def test_series_page_matches_by_title_ignoring_series_prefix(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    wid = _plain_owned("Forensic Genealogist, Book 2: The Lost Fortune", AUTHOR["name"])
    page = pat.get(f"{P}/series/s-fg").json()
    assert {b["title"]: b["state"] for b in page["books"]} == {"Hiding the Past": "missing", "The Lost Fortune": "owned"}
    assert page["books"][1]["work_id"] == wid


def test_different_author_same_title_is_not_a_match(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    _plain_owned("Hiding the Past", "Somebody Else")
    page = pat.get(f"{P}/authors/c-nd").json()
    assert {b["state"] for b in page["books"]} == {"missing"}


def test_search_does_not_offer_an_owned_book_that_has_no_provider_id(families, monkeypatch):
    _provider(monkeypatch)
    monkeypatch.setattr(family.metadata, "search", lambda q, limit=20, offset=0: [
        {"id": "x-1", "title": "Hiding the Past", "authors": [AUTHOR["name"]]}, {"id": "x-2", "title": "Other", "authors": [AUTHOR["name"]]}])
    pat, _ = families["s"]["pat"]
    _plain_owned("Hiding the Past", AUTHOR["name"])
    found = pat.get(f"{P}/requests/search?q=hiding&limit=5").json()
    assert [b["metadata_id"] for b in found["books"]] == ["x-2"]
    assert [b["title"] for b in found["in_library"]] == ["Hiding the Past"]


def test_metadata_id_wins_over_title_match(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    plain = _plain_owned("Hiding the Past: A Mystery", AUTHOR["name"])
    tagged = metadata_work(monkeypatch, "w-1")
    helpers.own(tagged)
    page = pat.get(f"{P}/authors/c-nd").json()
    assert page["books"][0]["work_id"] == tagged != plain


# ---------- #877: owned books the provider lacks, and big authors ----------
def _own_unlisted(title="The Spyglass File"):
    from app.services import migration
    wid = migration._find_or_create_stub({"title": title, "author": AUTHOR["name"], "identifiers": {}})
    helpers.own(wid)
    return wid


def test_author_page_adds_owned_books_the_provider_does_not_list(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    wid = _own_unlisted()
    page = pat.get(f"{P}/authors/c-nd").json()
    assert page["total"] == 4
    extra = [b for b in page["books"] if b["title"] == "The Spyglass File"]
    assert len(extra) == 1 and extra[0]["state"] == "owned" and extra[0]["work_id"] == wid
    assert {b["title"] for b in page["books"]} >= {"Hiding the Past", "The Lost Fortune", "Orange Lilies"}


def test_owned_book_the_provider_lists_is_not_duplicated(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    helpers.own(metadata_work(monkeypatch, "w-1"))
    page = pat.get(f"{P}/authors/c-nd").json()
    assert [b["title"] for b in page["books"]].count("Hiding the Past") == 1 and page["total"] == 3


def test_series_page_adds_owned_series_members_the_provider_lacks(families, monkeypatch):
    _provider(monkeypatch)
    pat, _ = families["s"]["pat"]
    wid = _own_unlisted()
    sid = db.uid()
    with db.tx() as conn:
        conn.execute("INSERT INTO series(id,metadata_id,name,created_at,updated_at) VALUES (?,?,?,?,?)", (sid, "s-fg", "Forensic Genealogist", db.now(), db.now()))
        conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, "9"))
    page = pat.get(f"{P}/series/s-fg").json()
    assert [b["title"] for b in page["books"]] == ["Hiding the Past", "The Lost Fortune", "The Spyglass File"]
    assert page["books"][2]["state"] == "owned"


def test_slow_provider_gives_a_partial_page_not_a_502_then_the_full_list(families, monkeypatch):
    import threading
    from app.services import provider_browse
    _provider(monkeypatch)
    gate = threading.Event()

    def slow(mid, refresh=False, hydrate=True):
        if not hydrate:
            return []
        gate.wait(10)
        return _works()
    monkeypatch.setattr(metadata, "contributor_works", slow)
    monkeypatch.setattr(provider_browse, "AUTHOR_WAIT", 0.05)
    pat, _ = families["s"]["pat"]
    _own_unlisted()
    page = pat.get(f"{P}/authors/c-nd")
    assert page.status_code == 200
    body = page.json()
    assert body["loading"] is True and "Still loading" in body["note"]
    assert [b["title"] for b in body["books"]] == ["The Spyglass File"]
    gate.set()
    provider_browse._authors["c-nd"]["done"].wait(5)
    body = pat.get(f"{P}/authors/c-nd").json()
    assert body["loading"] is False and body["note"] is None and body["total"] == 4


def test_huge_author_is_paged_with_show_more(families, monkeypatch):
    _provider(monkeypatch)
    big = [{"id": f"w-{i}", "title": f"Book {i}", "contributors": [{"name": AUTHOR["name"], "role": "author"}], "series": []} for i in range(130)]
    monkeypatch.setattr(metadata, "contributor_works", lambda mid, refresh=False, hydrate=True: big)
    pat, _ = families["s"]["pat"]
    first = pat.get(f"{P}/authors/c-nd?limit=50").json()
    assert first["total"] == 130 and len(first["books"]) == 50 and first["has_more"] is True
    last = pat.get(f"{P}/authors/c-nd?limit=50&offset=100").json()
    assert [b["title"] for b in last["books"]] == [f"Book {i}" for i in range(100, 130)] and last["has_more"] is False


def test_author_that_fails_with_nothing_in_the_library_is_still_a_502_after_the_fetch(families, monkeypatch):
    _provider(monkeypatch)
    monkeypatch.setattr(metadata, "contributor_works", lambda mid, refresh=False, hydrate=True: (_ for _ in ()).throw(RuntimeError("down")))
    pat, _ = families["s"]["pat"]
    assert pat.get(f"{P}/authors/c-nd").status_code == 502


# ---------- #875: browser-verify run 12159, checks 2 and 5 ----------
GOODWIN_11 = ["Hiding the Past", "The Lost Ancestor", "The Orange Lilies", "The America Ground", "The Wicked Trade", "The Missing Man",
              "The Wychwood Chase", "The Sterling Affair", "The Chester Sacrifice", "The Fallen Soldier", "Unknown Unknowns"]
FIND_STATE = {"owned": "In the library", "requested": "Requested", "in_library": "In the catalogue", "missing": "Not requested"}  # player.js


def _browser_verify_seed():
    """The book scripts/browser-verify-seed.py owns, made the same way."""
    import helpers_seed
    from app.services import migration
    wid = migration._find_or_create_stub({"title": "The Spyglass File", "author": "Nathan Dylan Goodwin", "identifiers": {}})
    helpers_seed.own(wid)
    return wid


def _marks(page):
    """The counts browser-verify check 2 asserts on."""
    counts = dict.fromkeys(FIND_STATE.values(), 0)
    for b in page["books"]:
        counts[FIND_STATE[b["state"]]] += 1
    return counts


def _goodwin(monkeypatch, titles):
    works = [{"id": f"ol-{i}", "title": t, "contributors": [{"name": "Nathan Dylan Goodwin", "role": "author"}], "series": []} for i, t in enumerate(titles)]
    monkeypatch.setattr(metadata, "contributor_works", lambda mid, refresh=False, hydrate=True: works)


def test_find_state_labels_match_the_player():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "app" / "static" / "player.js").read_text()
    assert "const FIND_STATE = { " + ", ".join(f"{k}: '{v}'" for k, v in FIND_STATE.items()) + " };" in js


def test_seeded_owned_book_is_in_the_library_when_the_provider_bibliography_lacks_it(families, monkeypatch):
    # Run 12159: Open Library's 11 Goodwin works had no Spyglass File, so nothing matched and the page
    # showed Not requested 11, In the library 0. The library's own copy must still be listed as owned.
    _provider(monkeypatch)
    _goodwin(monkeypatch, GOODWIN_11)
    wid = _browser_verify_seed()
    pat, _ = families["s"]["pat"]
    page = pat.get(f"{P}/authors/c-nd").json()
    assert _marks(page) == {"In the library": 1, "Requested": 0, "In the catalogue": 0, "Not requested": 11}
    assert [(b["title"], b["work_id"]) for b in page["books"] if b["state"] == "owned"] == [("The Spyglass File", wid)]


def test_seeded_owned_book_matches_the_provider_row_by_title_and_author(families, monkeypatch):
    _provider(monkeypatch)
    _goodwin(monkeypatch, GOODWIN_11 + ["The Spyglass File (Forensic Genealogist #5)"])
    wid = _browser_verify_seed()
    pat, _ = families["s"]["pat"]
    page = pat.get(f"{P}/authors/c-nd").json()
    assert _marks(page) == {"In the library": 1, "Requested": 0, "In the catalogue": 0, "Not requested": 11}
    owned = [b for b in page["books"] if b["state"] == "owned"]
    assert [(b["metadata_id"], b["work_id"]) for b in owned] == [("ol-11", wid)] and page["total"] == 12


def test_author_with_nothing_in_the_library_and_a_slow_provider_is_a_partial_page_not_a_502(families, monkeypatch):
    # Run 12159's Terry Pratchett 502: the request waited on the whole bibliography and timed out after 30s.
    import threading
    from app.services import provider_browse
    _provider(monkeypatch)
    gate = threading.Event()

    def slow(mid, refresh=False, hydrate=True):
        if not hydrate:
            return []
        gate.wait(10)
        return _works()
    monkeypatch.setattr(metadata, "contributor_works", slow)
    monkeypatch.setattr(provider_browse, "AUTHOR_WAIT", 0.05)
    pat, _ = families["s"]["pat"]
    r = pat.get(f"{P}/authors/c-nd")
    assert r.status_code == 200, r.text
    assert r.json()["loading"] is True and r.json()["books"] == []
    gate.set()
    provider_browse._authors["c-nd"]["done"].wait(5)
    body = pat.get(f"{P}/authors/c-nd").json()
    assert body["loading"] is False and _marks(body)["Not requested"] == 3 and _marks(body)["In the library"] == 0


def test_request_all_counts_real_failures_and_marks_library_matched_books_requested(families, monkeypatch):
    _provider(monkeypatch); _own_upsert(monkeypatch)
    pat, ph = families["s"]["pat"]
    real = family.submit

    def flaky(user, **kw):
        if kw.get("metadata_id") == "w-2":
            raise ValueError("provider id not resolvable")
        return real(user, **kw)
    monkeypatch.setattr(family, "submit", flaky)
    r = pat.post(f"{P}/series/s-fg/request-all", json={"kinds": ["ebook"]}, headers=ph).json()
    assert (r["requested"], r["skipped"], r["failed"], r["failed_titles"]) == (1, 0, 1, ["The Lost Fortune"])


def test_open_request_on_metadata_id_marks_library_matched_book_requested(families, monkeypatch):
    from app.services import provider_browse
    uid = families["ids"]["pat"]
    wid = metadata_work(monkeypatch, "w-9")  # a library work with nothing owned or wanted
    monkeypatch.setattr(provider_browse, "match_library", lambda works: {"w-2": wid})
    works = [{"id": "w-2", "title": "The Lost Fortune"}]
    assert provider_browse.book_states(works, {"id": uid})["w-2"]["state"] == "in_library"
    db.execute("INSERT INTO requests(id,user_id,metadata_id,title,kinds_json,status,created_at,updated_at) VALUES ('rq1',?,?,?,?,'approved','t','t')",
               (uid, "w-2", "x", '["ebook"]'))
    assert provider_browse.book_states(works, {"id": uid})["w-2"]["state"] == "requested"


def test_search_warms_the_top_author_so_the_click_finds_the_fetch_under_way(families, monkeypatch):
    from app.services import provider_browse
    _provider(monkeypatch)
    provider_browse.clear_author_cache()
    monkeypatch.setattr(metadata, "search_contributors", lambda q, limit=10: [AUTHOR])
    monkeypatch.setattr(metadata, "search_series", lambda q, limit=10: [])
    monkeypatch.setattr(metadata, "contributor_works", lambda mid, refresh=False, hydrate=True: _works())
    pat, _ = families["s"]["pat"]
    assert pat.get(f"{P}/requests/search?q=goodwin&limit=12").json()["authors"]
    assert AUTHOR["id"] in provider_browse._authors
    provider_browse._authors[AUTHOR["id"]]["done"].wait(5)
    assert provider_browse._authors[AUTHOR["id"]]["works"]


def test_big_author_shows_what_the_provider_already_holds_while_the_full_fetch_runs_then_finishes(families, monkeypatch):
    import threading
    from app.services import provider_browse
    _provider(monkeypatch)
    provider_browse.clear_author_cache()
    gate = threading.Event()
    full = [{"id": f"w-{i}", "title": f"Book {i}", "contributors": [{"name": AUTHOR["name"], "role": "author"}], "series": []} for i in range(200)]
    calls = []

    def works(mid, refresh=False, hydrate=True):
        calls.append(hydrate)
        if not hydrate:
            return full[:5]  # the provider already holds a few
        gate.wait(10)
        return full
    monkeypatch.setattr(metadata, "contributor_works", works)
    monkeypatch.setattr(provider_browse, "AUTHOR_WAIT", 0.3)
    pat, _ = families["s"]["pat"]
    body = pat.get(f"{P}/authors/c-nd").json()
    assert body["loading"] is True and body["total"] == 5 and "Still loading" in body["note"]
    gate.set()
    provider_browse._authors["c-nd"]["done"].wait(5)
    body = pat.get(f"{P}/authors/c-nd").json()
    assert body["loading"] is False and body["note"] is None and body["total"] == 200
    assert calls == [False, True]  # one quick look, one full fetch: the author is not hydrated twice


def test_full_fetch_failing_after_a_quick_look_keeps_the_partial_list_and_stops_loading(families, monkeypatch):
    from app.services import provider_browse
    _provider(monkeypatch)
    provider_browse.clear_author_cache()

    def works(mid, refresh=False, hydrate=True):
        if not hydrate:
            return _works()[:2]
        raise RuntimeError("provider timed out")
    monkeypatch.setattr(metadata, "contributor_works", works)
    provider_browse._hydrate("c-nd")
    provider_browse._authors["c-nd"]["done"].wait(5)
    ent = provider_browse._authors["c-nd"]
    assert ent["loading"] is False and ent["error"] is not None and len(ent["works"]) == 2
    pat, _ = families["s"]["pat"]
    # nothing in the library by this author, and the full fetch failed: the 502 rule applies, not a permanent 'loading'
    assert pat.get(f"{P}/authors/c-nd").status_code == 502


def test_full_fetch_succeeding_while_the_trailing_contributor_call_fails_still_lists_the_books(families, monkeypatch):
    from app.services import provider_browse
    _provider(monkeypatch)
    provider_browse.clear_author_cache()
    calls = []

    def contributor(mid, refresh=False, hydrate=True):
        calls.append(hydrate)
        if len(calls) > 1:
            raise RuntimeError("contributor lookup down")
        return {"id": mid, "name": AUTHOR["name"]}
    monkeypatch.setattr(metadata, "get_contributor", contributor)
    pat, _ = families["s"]["pat"]
    body = pat.get(f"{P}/authors/c-nd").json()
    assert body["loading"] is False and body["note"] is None and body["total"] == len(_works())
    assert provider_browse._authors["c-nd"]["error"] is None
