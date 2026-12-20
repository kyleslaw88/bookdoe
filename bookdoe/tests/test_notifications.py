"""Notification inbox for scan, match and maintenance events (P5-30, issue #302)."""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db, migrations
from app.main import app
from app.services import maintenance, notifications, scanner
from app.services import search_candidates as sc
from app.services.maintenance import Finding

from test_scanner import make_epub, seed_work


def _all(**filters) -> list[dict]:
    return notifications.list_notifications(limit=200, **filters)["items"]


def _root(path, mode="adopt") -> str:
    rid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO root_folders(id,name,path,media_kind,management_mode,created_at,updated_at) VALUES (?,?,?,'ebook',?,?,?)",
                  (rid, "Books", str(path), mode, t, t))
    return rid


# ---------- scan_complete ----------

def test_scan_complete_notification(tmp_path, monkeypatch):
    make_epub(tmp_path / "Test Book.epub")
    make_epub(tmp_path / "broken.epub", isbn="9780000000001")
    wid, _ = seed_work()
    real_inspect = scanner.inspect_file

    def inspect(path, root=None):
        if path.name == "broken.epub":
            raise OSError("unreadable")
        return real_inspect(path, root=root)

    monkeypatch.setattr(scanner, "inspect_file", inspect)
    rid = _root(tmp_path)
    with TestClient(app) as c:
        resp = c.post(f"/api/v1/roots/{rid}/scan", json={})
    assert resp.status_code == 200, resp.text
    run = resp.json()
    assert run["files_seen"] == 2 and run["matched"] == 1 and run["errors"] == 1

    (n,) = _all(type="scan_complete")
    assert n["title"] == "Scan of Books complete"
    assert n["body"] == "2 files scanned, 1 matches found, 1 errors"
    assert n["severity"] == "warning"  # the scan had errors
    assert (n["related_entity_type"], n["related_entity_id"]) == ("scan_run", run["run_id"])
    assert n["read"] is False
    # An exact match auto-adopted during the scan is counted in the summary, not notified per file.
    assert _all(type="match_found") == []
    assert db.one("SELECT COUNT(*) n FROM media_files WHERE asset_id IN (SELECT id FROM media_assets WHERE work_id=?)", (wid,))["n"] == 1


def test_clean_scan_notifies_at_info_severity(tmp_path):
    make_epub(tmp_path / "Test Book.epub")
    seed_work()
    scanner.scan_root(_root(tmp_path, mode="observe"))
    (n,) = _all(type="scan_complete")
    assert n["severity"] == "info" and n["body"] == "1 files scanned, 1 matches found, 0 errors"


# ---------- match_found ----------

def test_match_found_notification(tmp_path):
    """Promoting a scan candidate (adopting it into a Work) notifies with that Work."""
    make_epub(tmp_path / "Test Book.epub")
    wid, eid = seed_work()
    scanner.scan_root(_root(tmp_path, mode="observe"))  # observe: matched, but nothing adopted
    assert _all(type="match_found") == []
    cand = db.one("SELECT id FROM scan_candidates WHERE status='matched'")
    with TestClient(app) as c:
        resp = c.post(f"/api/v1/scan-candidates/{cand['id']}/adopt", json={})
    assert resp.status_code == 200, resp.text

    (n,) = _all(type="match_found")
    assert (n["related_entity_type"], n["related_entity_id"]) == ("work", wid)
    assert n["title"] == "Scan candidate adopted: Test Book"
    assert "Work: Test Book" in n["body"] and "Edition: Test Book" in n["body"] and "Test Book.epub (ebook, epub)" in n["body"]
    assert n["severity"] == "info"


def test_promoting_a_search_candidate_notifies_once():
    t = db.now()
    cid = db.uid()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO search_candidates(id,query,title,authors_json,contributors_json,series_json,identifiers_json,cover_refs_json,"
            "providers_json,provider_evidence_json,match_score,status,created_at,updated_at) "
            "VALUES (?,'q','Promotable Book','[\"Jane Author\"]','[]','[]','[]','[]','[\"openlibrary\"]','{}',0.8,'pending',?,?)",
            (cid, t, t),
        )
    with TestClient(app) as c:
        resp = c.post(f"/api/v1/search-candidates/{cid}/promote", json={})
    assert resp.status_code == 200, resp.text
    wid = resp.json()["id"]
    sc.promote_candidate(cid)  # idempotent re-promote: no second notification
    (n,) = _all(type="match_found")
    assert n["related_entity_id"] == wid
    assert n["title"] == "Search candidate added: Promotable Book"
    assert "Providers: openlibrary" in n["body"]


# ---------- maintenance_alert ----------

@pytest.fixture
def stub(monkeypatch):
    state = {"findings": [Finding("stub_kind", "error", "file", "f1", detail={"reason": "zip is truncated"})]}
    monkeypatch.setitem(maintenance.DETECTORS, "stub", maintenance.Detector("stub", ("stub_kind",), lambda ctx: iter(state["findings"])))
    return state


def test_maintenance_alert_notification(stub):
    maintenance.run_detector("stub")
    issue = maintenance.list_issues(kind="stub_kind")["items"][0]
    (n,) = _all(type="maintenance_alert")
    assert (n["related_entity_type"], n["related_entity_id"]) == ("maintenance_issue", issue["id"])
    assert n["severity"] == "error"
    assert n["title"] == "Maintenance: stub kind"
    assert n["body"] == "stub_kind on file f1 (reason: zip is truncated)"

    maintenance.run_detector("stub")  # re-found while open: no new alert
    assert len(_all(type="maintenance_alert")) == 1
    stub["findings"] = []
    maintenance.run_detector("stub")  # auto-resolved: no alert
    assert len(_all(type="maintenance_alert")) == 1
    stub["findings"] = [Finding("stub_kind", "error", "file", "f1")]
    maintenance.run_detector("stub")  # reopened: needs a person again
    assert len(_all(type="maintenance_alert")) == 2


def test_maintenance_alerts_roll_up_past_the_cap(stub):
    cap = notifications.MAINTENANCE_ALERT_CAP
    stub["findings"] = [Finding("stub_kind", "warning" if i else "error", "file", f"f{i}") for i in range(cap + 5)]
    maintenance.run_detector("stub")
    alerts = _all(type="maintenance_alert")
    assert len(alerts) == cap + 1
    (rollup,) = [a for a in alerts if a["related_entity_id"] is None]
    assert rollup["title"] == "Maintenance: 5 more issues from stub"
    assert "stub_kind" in rollup["body"]


# ---------- API: list, mark read, clear ----------

def test_notification_list_pagination():
    for i in range(50):
        notifications.create("import_error" if i % 2 else "scan_complete", "error" if i % 5 == 0 else "info", f"n{i}")
    with TestClient(app) as c:
        first = c.get("/api/v1/notifications?limit=20").json()
        second = c.get("/api/v1/notifications?limit=20&offset=20").json()
        third = c.get("/api/v1/notifications?limit=20&offset=40").json()
        by_type = c.get("/api/v1/notifications?type=import_error").json()
        by_severity = c.get("/api/v1/notifications?severity=error").json()
        assert c.get("/api/v1/notifications?type=bogus").status_code == 422
    assert first["total"] == second["total"] == third["total"] == 50
    assert first["unread"] == 50
    assert [len(p["items"]) for p in (first, second, third)] == [20, 20, 10]
    ids = [x["id"] for p in (first, second, third) for x in p["items"]]
    assert len(set(ids)) == 50
    assert by_type["total"] == 25 and {x["type"] for x in by_type["items"]} == {"import_error"}
    assert by_severity["total"] == 10 and {x["severity"] for x in by_severity["items"]} == {"error"}


def test_mark_read():
    nid = notifications.create("match_found", "info", "Found it")
    other = notifications.create("match_found", "info", "Still unread")
    with TestClient(app) as c:
        resp = c.post(f"/api/v1/notifications/{nid}/read")
        assert resp.status_code == 200 and resp.json()["read"] is True
        unread = c.get("/api/v1/notifications?read=false").json()
        everything = c.get("/api/v1/notifications").json()
        assert c.post("/api/v1/notifications/nope/read").status_code == 404
    assert [x["id"] for x in unread["items"]] == [other]
    assert unread["unread"] == 1
    assert {x["id"] for x in everything["items"]} == {nid, other}  # read ones still listed by default


def test_bulk_clear_removes_only_read_notifications():
    read_id = notifications.create("scan_complete", "info", "old")
    keep = notifications.create("scan_complete", "info", "new")
    notifications.mark_read(read_id)
    with TestClient(app) as c:
        assert c.delete("/api/v1/notifications").json() == {"deleted": 1}
        assert [x["id"] for x in c.get("/api/v1/notifications").json()["items"]] == [keep]


def test_create_rejects_unknown_type_and_severity():
    with pytest.raises(ValueError):
        notifications.create("bogus", "info", "x")
    with pytest.raises(ValueError):
        notifications.create("scan_complete", "loud", "x")


# ---------- migration ----------

LEGACY = ("CREATE TABLE notifications (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL, "
          "secret_enc TEXT, events_json TEXT NOT NULL DEFAULT '[\"*\"]', enabled INTEGER NOT NULL DEFAULT 1, "
          "created_at REAL NOT NULL, updated_at REAL NOT NULL)")


def _legacy_conn(rows: int) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(LEGACY)
    for i in range(rows):
        conn.execute("INSERT INTO notifications(id,name,kind,url,created_at,updated_at) VALUES (?,?,'webhook','https://hook.invalid',0,0)",
                     (f"h{i}", f"hook {i}"))
    return conn


def test_migration_replaces_an_empty_legacy_webhook_table():
    conn = _legacy_conn(0)
    assert migrations._migrate_notifications(conn) == {"tables_created": 1, "legacy_dropped": 1, "legacy_renamed": 0, "already_applied": 0}
    migrations._validate_notifications(conn)
    assert not migrations._table_exists(conn, "notification_webhooks")
    assert migrations._migrate_notifications(conn)["already_applied"] == 1


def test_migration_keeps_legacy_webhook_rows_under_a_new_name():
    conn = _legacy_conn(2)
    assert migrations._migrate_notifications(conn)["legacy_renamed"] == 1
    migrations._validate_notifications(conn)
    assert conn.execute("SELECT COUNT(*) FROM notification_webhooks").fetchone()[0] == 2


def test_fresh_database_has_the_notification_columns():
    with db.session() as conn:
        cols = migrations._columns(conn, "notifications")
    assert {"id", "type", "severity", "title", "body", "related_entity_type", "related_entity_id", "read", "created_at"} <= cols
