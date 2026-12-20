"""POST/GET /api/v1/reading-progress (#410): the flat, body-addressed way to save and
read this account's position in an ebook, stored in media_progress per user and asset."""
import pytest
from fastapi.testclient import TestClient

from app import db
from app import main as main_module

from test_reader import _asset, _audiobook, _epub_book, _file, household, local_mode  # noqa: F401 - fixtures

app = main_module.app

CFI = "epubcfi(/6/14[chap05]!/4/2/14/1:0)"


def test_schema_stores_work_user_asset_location_percent_and_time():
    cols = {r["name"] for r in db.all("PRAGMA table_info(media_progress)")}
    assert {"work_id", "user_id", "asset_id", "location", "percent", "position", "updated_at"} <= cols
    pk = sorted((r["pk"], r["name"]) for r in db.all("PRAGMA table_info(media_progress)") if r["pk"])
    assert [n for _, n in pk] == ["asset_id", "user_id"]


def test_post_creates_then_updates_one_record(tmp_path):
    work_id, aid, _, _ = _epub_book(tmp_path)
    with TestClient(app) as c:
        r = c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": CFI, "percent": 0.25})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["applied"] is True and body["work_id"] == work_id and body["asset_id"] == aid
        assert body["location"] == CFI and body["percent"] == 0.25
        assert body["last_read_at"] == body["updated_at"] > 0
        r = c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": "42", "percent": 0.5})
        assert r.status_code == 200, r.text
    row = db.one("SELECT location,percent FROM media_progress WHERE asset_id=? AND user_id='anonymous'", (aid,))
    assert row == {"location": "42", "percent": 0.5}
    assert db.one("SELECT COUNT(*) AS n FROM media_progress")["n"] == 1


def test_get_returns_this_users_progress_for_the_work(tmp_path):
    work_id, aid, _, _ = _epub_book(tmp_path)
    other_work, other_aid, _, _ = _epub_book(tmp_path, title="Other Book")
    with TestClient(app) as c:
        c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": CFI, "percent": 0.4})
        c.post("/api/v1/reading-progress", json={"work_id": other_work, "asset_id": other_aid, "location": "7", "percent": 0.1})
        r = c.get("/api/v1/reading-progress", params={"work_id": work_id})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["work_id"] == work_id
        assert [(i["asset_id"], i["kind"], i["location"], i["percent"]) for i in body["items"]] == [(aid, "ebook", CFI, 0.4)]
        assert body["items"][0]["last_read_at"] == body["items"][0]["updated_at"]
        # A work with no position yet answers an empty list, not 404.
        fresh, _, _, _ = _epub_book(tmp_path, title="Unopened Book")
        assert c.get("/api/v1/reading-progress", params={"work_id": fresh}).json()["items"] == []
        assert c.get("/api/v1/reading-progress").status_code == 422


def test_same_location_twice_is_one_row(tmp_path):
    work_id, aid, _, _ = _epub_book(tmp_path)
    payload = {"work_id": work_id, "asset_id": aid, "location": CFI, "percent": 0.3}
    with TestClient(app) as c:
        a = c.post("/api/v1/reading-progress", json=payload).json()
        b = c.post("/api/v1/reading-progress", json=payload).json()
        assert (a["location"], a["percent"]) == (b["location"], b["percent"])
        assert len(c.get("/api/v1/reading-progress", params={"work_id": work_id}).json()["items"]) == 1
    assert db.one("SELECT COUNT(*) AS n FROM media_progress WHERE asset_id=?", (aid,))["n"] == 1


def test_progress_is_per_asset_for_a_work_with_several_formats(tmp_path):
    work_id, epub_aid, _, _ = _epub_book(tmp_path)
    pdf_aid = _asset(work_id, "ebook", "pdf")
    p = tmp_path / "book.pdf"
    p.write_bytes(b"%PDF-1.4 fake")
    _file(pdf_aid, p)
    with TestClient(app) as c:
        c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": epub_aid, "location": CFI, "percent": 0.6})
        c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": pdf_aid, "location": "12", "percent": 0.1})
        items = {i["asset_id"]: i for i in c.get("/api/v1/reading-progress", params={"work_id": work_id}).json()["items"]}
        assert items[epub_aid]["location"] == CFI and items[epub_aid]["percent"] == 0.6
        assert items[pdf_aid]["location"] == "12" and items[pdf_aid]["percent"] == 0.1
        only = c.get("/api/v1/reading-progress", params={"work_id": work_id, "asset_id": pdf_aid}).json()["items"]
        assert [i["asset_id"] for i in only] == [pdf_aid]


def test_audio_progress_carries_a_timestamp_position(tmp_path):
    work_id, aid, fids = _audiobook(tmp_path)
    with TestClient(app) as c:
        r = c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "file_id": fids[2], "position": 311.4, "percent": 0.5})
        assert r.status_code == 200, r.text
        item = c.get("/api/v1/reading-progress", params={"work_id": work_id}).json()["items"][0]
        assert (item["kind"], item["file_id"], item["position"]) == ("audiobook", fids[2], 311.4)


def test_post_rejects_an_asset_of_another_work_and_unknown_fields(tmp_path):
    work_id, _, _, _ = _epub_book(tmp_path)
    _, other_aid, _, _ = _epub_book(tmp_path, title="Other Book")
    with TestClient(app) as c:
        r = c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": other_aid, "percent": 0.5})
        assert r.status_code == 404
        r = c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": other_aid, "page": 3})
        assert r.status_code == 422
    assert db.one("SELECT COUNT(*) AS n FROM media_progress")["n"] == 0


def test_work_detail_includes_the_progress(tmp_path):
    work_id, aid, _, _ = _epub_book(tmp_path)
    with TestClient(app) as c:
        assert c.get(f"/api/v1/library/{work_id}").json()["progress"] == []
        c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": CFI, "percent": 0.4})
        progress = c.get(f"/api/v1/library/{work_id}").json()["progress"]
        assert [(p["asset_id"], p["location"], p["percent"]) for p in progress] == [(aid, CFI, 0.4)]


def test_deleting_the_work_deletes_its_progress(tmp_path):
    work_id, aid, _, _ = _epub_book(tmp_path)
    with TestClient(app) as c:
        c.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": CFI, "percent": 0.4})
    assert db.one("SELECT COUNT(*) AS n FROM media_progress WHERE work_id=?", (work_id,))["n"] == 1
    with db.tx() as conn:
        conn.execute("DELETE FROM works WHERE id=?", (work_id,))
    assert db.one("SELECT COUNT(*) AS n FROM media_progress WHERE work_id=?", (work_id,))["n"] == 0


# ---------- accounts ----------
@pytest.fixture
def two_readers(local_mode):
    """An admin and a second full account, each with its own cookie session."""
    with TestClient(app) as admin:
        r = admin.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-admin-password"})
        assert r.status_code == 200, r.text
        admin_csrf = r.json()["csrf"]
        r = admin.post("/api/v1/users", json={"username": "partner", "password": "a-very-long-partner-password"},
                       headers={"X-CSRF-Token": admin_csrf})
        assert r.status_code == 201, r.text
        other = TestClient(app)
        r = other.post("/api/v1/auth/login", json={"username": "partner", "password": "a-very-long-partner-password"})
        assert r.status_code == 200, r.text
        yield (admin, admin_csrf), (other, r.json()["csrf"])


def test_progress_is_stored_per_user(two_readers, tmp_path):
    (admin, admin_csrf), (other, other_csrf) = two_readers
    work_id, aid, _, _ = _epub_book(tmp_path)
    r = admin.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": "10", "percent": 0.1},
                   headers={"X-CSRF-Token": admin_csrf})
    assert r.status_code == 200, r.text
    assert other.get("/api/v1/reading-progress", params={"work_id": work_id}).json()["items"] == []
    r = other.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "location": "90", "percent": 0.9},
                   headers={"X-CSRF-Token": other_csrf})
    assert r.status_code == 200, r.text
    mine = admin.get("/api/v1/reading-progress", params={"work_id": work_id}).json()["items"]
    theirs = other.get("/api/v1/reading-progress", params={"work_id": work_id}).json()["items"]
    assert [(i["location"], i["percent"]) for i in mine] == [("10", 0.1)]
    assert [(i["location"], i["percent"]) for i in theirs] == [("90", 0.9)]
    assert db.one("SELECT COUNT(*) AS n FROM media_progress WHERE asset_id=?", (aid,))["n"] == 2


def test_post_needs_a_csrf_token_on_a_cookie_session(two_readers, tmp_path):
    (admin, _), _ = two_readers
    work_id, aid, _, _ = _epub_book(tmp_path)
    r = admin.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "percent": 0.5})
    assert r.status_code == 403


def test_unauthenticated_requests_get_401(local_mode, tmp_path):
    work_id, aid, _, _ = _epub_book(tmp_path)
    with TestClient(app) as anon:
        assert anon.get("/api/v1/reading-progress", params={"work_id": work_id}).status_code == 401
        assert anon.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "percent": 0.5}).status_code == 401
    assert db.one("SELECT COUNT(*) AS n FROM media_progress")["n"] == 0


def test_a_kid_cannot_read_or_write_progress_on_a_hidden_book(household):
    kid, csrf = household["kid"], household["kid_csrf"]
    work_id, aid, _, _ = household["adult"]
    assert kid.get("/api/v1/reading-progress", params={"work_id": work_id}).status_code == 404
    r = kid.post("/api/v1/reading-progress", json={"work_id": work_id, "asset_id": aid, "percent": 0.5}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 404
    kids_work, kids_aid, _, _ = household["kids"]
    r = kid.post("/api/v1/reading-progress", json={"work_id": kids_work, "asset_id": kids_aid, "percent": 0.5}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert db.one("SELECT COUNT(*) AS n FROM media_progress WHERE work_id=?", (work_id,))["n"] == 0
