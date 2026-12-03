"""Request detail: timeline and links (#859 part D), plus links in Management history."""
from app import db
from app.services import family

import helpers
from test_family_controls import families, local_mode  # noqa: F401  (fixtures)
from test_search_on_request import world, _request  # noqa: F401


def _steps(body):
    return [t["step"] for t in body["timeline"]]


def _detail(world, who, rid):
    c, _ = world.fam["s"][who]
    r = c.get(f"/api/player/v1/requests/{rid}")
    assert r.status_code == 200, r.text
    return r.json()


def test_full_lifecycle_timeline_is_ordered(world):
    body = _request(world, "pat", ["ebook"], work="fresh")
    wid = world.fam["fresh"]
    db.add_history("download.completed", "Download completed: x", work_id=wid, data={})
    db.add_history("download.imported", "Imported 1 file(s) for Fresh Book", work_id=wid, data={})
    d = _detail(world, "pat", body["id"])
    steps = _steps(d)
    assert steps[0] == "requested" and steps[1] == "approved"
    assert steps.index("searched") < steps.index("downloaded") < steps.index("imported")
    ats = [t["at"] for t in d["timeline"]]
    assert ats == sorted(ats)
    assert all(t["label"] for t in d["timeline"])


def test_pending_kid_request_shows_only_requested_and_search_never_ran(world):
    body = _request(world, "owen", ["ebook"])
    d = _detail(world, "owen", body["id"])
    assert _steps(d) == ["requested"]


def test_denied_and_cancelled_end_the_timeline(world):
    body = _request(world, "evan", ["ebook"])
    jane, jh = world.fam["s"]["jane"]
    jane.post(f"/api/player/v1/approvals/{body['id']}/deny", json={"note": "later"}, headers=jh)
    d = _detail(world, "evan", body["id"])
    assert _steps(d) == ["requested", "denied"] and d["timeline"][1]["detail"] == "later"
    other = _request(world, "owen", ["ebook"], work="hidden2")
    c, h = world.fam["s"]["owen"]
    c.delete(f"/api/player/v1/requests/{other['id']}", headers=h)
    assert _steps(_detail(world, "owen", other["id"])) == ["requested", "cancelled"]


def test_events_of_another_request_for_the_same_work_are_not_mine(world):
    first = _request(world, "pat", ["ebook"], work="fresh")
    second = _request(world, "sam", ["ebook"], work="fresh")
    # The book is already downloading for the first request, so the second never searched:
    # its timeline must not borrow the first one's search.
    assert [t for t in _detail(world, "sam", second["id"])["timeline"] if t["step"] == "searched"] == []
    assert len([t for t in _detail(world, "pat", first["id"])["timeline"] if t["step"] == "searched"]) == 1


def test_old_request_without_any_request_events_still_renders(world):
    rid = db.uid()
    with db.tx() as conn:
        conn.execute("INSERT INTO requests(id,user_id,work_id,title,kinds_json,status,decided_at,created_at,updated_at) SELECT ?,id,?,'Old','[\"ebook\"]','approved',?,?,? FROM users WHERE username='pat'",
                     (rid, world.fam["shelf"], 1000.0, 999.0, 1000.0))
    db.add_history("release.grabbed", "Grabbed Old", work_id=world.fam["shelf"], data={})
    d = _detail(world, "pat", rid)
    assert _steps(d)[:2] == ["requested", "approved"]


def test_links_for_a_library_book_point_at_work_author_and_series(world):
    wid = world.fam["fresh"]
    _add_series(wid)
    body = _request(world, "pat", ["ebook"], work="fresh")
    lk = _detail(world, "pat", body["id"])["links"]
    assert lk["work"]["id"] == wid
    assert lk["author"]["id"] and lk["author"]["name"]
    assert lk["series"]["name"] == "The Series" and lk["series"]["position"] == "2"
    listed = world.fam["s"]["pat"][0].get("/api/player/v1/requests").json()["items"][0]
    assert listed["links"]["series"]["id"] == lk["series"]["id"]


def _add_series(wid):
    sid = db.uid()
    with db.tx() as conn:
        conn.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, "The Series", db.now(), db.now()))
        conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, "2"))


def test_request_for_a_book_the_library_has_nothing_about(world):
    c, h = world.fam["s"]["owen"]
    r = c.post("/api/player/v1/requests", json={"metadata_id": "ext-zzz", "title": "Never Seen", "author": "Nobody Known", "kinds": ["ebook"]}, headers=h)
    assert r.status_code == 201, r.text
    d = _detail(world, "owen", r.json()["id"])
    assert d["work_id"] is None and d["links"]["work"] is None and d["links"]["series"] is None
    assert d["links"]["author"] == {"id": None, "name": "Nobody Known"}
    assert _steps(d) == ["requested"]


def test_detail_is_private_to_the_requester_and_approver(world):
    body = _request(world, "owen", ["ebook"])
    mia, _ = world.fam["s"]["mia"]
    assert mia.get(f"/api/player/v1/requests/{body['id']}").status_code == 404
    assert world.fam["s"]["jane"][0].get(f"/api/player/v1/requests/{body['id']}").status_code == 200


def test_management_history_carries_work_and_author_ids(world):
    _request(world, "pat", ["ebook"], work="fresh")
    admin, _ = world.fam["s"]["ada"]
    items = admin.get("/api/v1/history?limit=50").json()["items"]
    row = next(i for i in items if i["event_type"] == "request.submitted")
    assert row["work_id"] == world.fam["fresh"] and row["title"] == "Fresh Book" and row["author_id"] and row["author_name"]
    nowork = [i for i in items if i["work_id"] is None]
    assert all(i["author_id"] is None for i in nowork)
