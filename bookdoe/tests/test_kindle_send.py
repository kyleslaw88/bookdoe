"""Send to Kindle end to end (#479): the saved address is the only recipient, the EPUB
(else the PDF) arrives at a real socket SMTP server with its own MIME type, oversize
files and works without EPUB/PDF are refused before any SMTP call, each send writes one
audit row without the full address, the hourly limit, and a dead relay is a visible
error with a failed audit row.
"""
import dataclasses
import email
import logging
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app import player_api
from app.config import settings as base_settings
from app.services import devices, migration

from test_kindle_relay_errors import MisbehavingSMTP

app = main_module.app
SENDER = "bookdoe@home.test"
KINDLE = "jane.doe@kindle.com"
EPUB_BYTES = b"PK\x03\x04 the epub content " * 20


class NoSMTP:
    """Fails the test if anything opens an SMTP connection."""
    opened = 0

    def __init__(self, *a, **k):
        NoSMTP.opened += 1
        raise AssertionError("SMTP must not be contacted")


@pytest.fixture
def relay():
    servers = []

    def make(fault=None):
        s = MisbehavingSMTP(fault); servers.append(s); return s
    yield make
    for s in servers:
        s.close()


def _configure(port):
    devices.set_smtp_config(host="127.0.0.1", port=port, username="", password=None, from_email=SENDER, tls_mode="none")


def _work(tmp_path, title, files):
    """A work with one owned ebook asset per (ext, bytes) pair; returns (work_id, {ext: asset_id})."""
    wid = migration._find_or_create_stub({"title": title, "author": "A", "identifiers": {}})
    assets = {}
    for ext, content in files:
        aid, t = db.uid(), db.now()
        p = tmp_path / f"{title}.{ext}"
        p.write_bytes(content)
        with db.tx() as conn:
            conn.execute("INSERT INTO media_assets(id,work_id,kind,format,status,monitored,has_acquisition_intent,added_at,updated_at) VALUES (?,?,'ebook',?,'owned',0,0,?,?)", (aid, wid, ext, t, t))
            conn.execute("INSERT INTO media_files(id,asset_id,path,size_bytes,embedded_json,adopted,managed,missing,discovered_at) VALUES (?,?,?,?,'{}',1,0,0,?)", (db.uid(), aid, str(p), len(content), t))
        assets[ext] = aid
    return wid, assets


@pytest.fixture
def world(monkeypatch, tmp_path):
    replaced = dataclasses.replace(base_settings, auth_mode="local")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    monkeypatch.setattr(player_api, "settings", replaced)
    player_api._kindle_sends.clear()
    _configure(25)
    with TestClient(app) as admin:
        r = admin.post("/api/v1/auth/setup", json={"username": "ada", "password": "a-very-long-ada-password"})
        ah = {"X-CSRF-Token": r.json()["csrf"]}
        admin.post("/api/v1/users", json={"username": "jane", "password": "a-very-long-jane-password", "account_type": "adult"}, headers=ah)
        jane = TestClient(app)
        jh = {"X-CSRF-Token": jane.post("/api/v1/auth/login", json={"username": "jane", "password": "a-very-long-jane-password"}).json()["csrf"]}
        t = db.now()
        with db.tx() as conn:
            conn.execute("INSERT INTO root_folders(id,name,path,media_kind,management_mode,created_at,updated_at) VALUES ('r','R',?,'ebook','adopt',?,?)", (str(tmp_path), t, t))
        works = {
            "both": _work(tmp_path, "Both", [("epub", EPUB_BYTES), ("pdf", b"%PDF-1.4 pdf")]),
            "pdf": _work(tmp_path, "Only Pdf", [("pdf", b"%PDF-1.4 only")]),
            "none": _work(tmp_path, "No Ebook", [("mobi", b"BOOKMOBI"), ("cbz", b"PK")]),
        }
        yield jane, jh, works
    player_api._kindle_sends.clear()


def _audit(work_id=None):
    rows = db.all("SELECT * FROM history WHERE event_type='kindle.send' ORDER BY created_at")
    return [r for r in rows if work_id is None or r["work_id"] == work_id]


def _set_address(jane, jh, value=KINDLE):
    return jane.put("/api/player/v1/kindle", json={"kindle_email": value}, headers=jh)


# 1. Settings: one validated Kindle address per user.
@pytest.mark.parametrize("bad", ["nope", "x@y", "a b@kindle.com", "jane@kindle.com\r\nBcc: x@evil.test", "@kindle.com", "j" * 250 + "@kindle.com"])
def test_a_malformed_address_is_rejected_with_a_message_and_not_saved(world, bad):
    jane, jh, _ = world
    assert _set_address(jane, jh).status_code == 200
    r = _set_address(jane, jh, bad)
    assert r.status_code in (400, 422) and r.json()["detail"]
    assert db.one("SELECT kindle_email FROM users WHERE username='jane'")["kindle_email"] == KINDLE, "the old address stays"
    r = jane.patch("/api/v1/auth/me", json={"kindle_email": bad}, headers=jh)
    assert r.status_code in (400, 422)
    assert db.one("SELECT kindle_email FROM users WHERE username='jane'")["kindle_email"] == KINDLE


@pytest.mark.parametrize("bad", ["nope", "a b@kindle.com", "jane@kindle.com\r\nBcc: x@evil.test", "jane@kindle.com\n", "j" * 250 + "@kindle.com"])
def test_admin_user_update_rejects_a_malformed_address_and_keeps_the_old_one(world, bad):
    jane, jh, _ = world
    assert _set_address(jane, jh).status_code == 200
    uid = db.one("SELECT id FROM users WHERE username='jane'")["id"]
    admin = TestClient(app)
    ah = {"X-CSRF-Token": admin.post("/api/v1/auth/login", json={"username": "ada", "password": "a-very-long-ada-password"}).json()["csrf"]}
    r = admin.patch(f"/api/v1/users/{uid}", json={"kindle_email": bad}, headers=ah)
    assert r.status_code in (400, 422) and r.json()["detail"]
    assert db.one("SELECT kindle_email FROM users WHERE id=?", (uid,))["kindle_email"] == KINDLE
    assert admin.patch(f"/api/v1/users/{uid}", json={"kindle_email": "  other@kindle.com "}, headers=ah).json()["kindle_email"] == "other@kindle.com"
    for empty in ("", None):
        _set_address(jane, jh)
        assert admin.patch(f"/api/v1/users/{uid}", json={"kindle_email": empty}, headers=ah).status_code == 200
        assert db.one("SELECT kindle_email FROM users WHERE id=?", (uid,))["kindle_email"] is None
    _set_address(jane, jh)
    assert admin.patch(f"/api/v1/users/{uid}", json={"display_name": "Jane"}, headers=ah).status_code == 200
    assert db.one("SELECT kindle_email FROM users WHERE id=?", (uid,))["kindle_email"] == KINDLE, "an omitted field leaves it alone"


def test_a_valid_address_is_saved(world):
    jane, jh, _ = world
    assert _set_address(jane, jh, f"  {KINDLE} ").json()["kindle_email"] == KINDLE
    assert jane.get("/api/player/v1/kindle").json()["kindle_email"] == KINDLE


# 2. The EPUB (PDF if no EPUB) arrives as an attachment, from the configured sender.
def test_fake_smtp_server_receives_one_message_with_the_epub_attachment(world, relay):
    jane, jh, works = world
    _set_address(jane, jh)
    srv = relay(None); _configure(srv.port)
    r = jane.post(f"/api/player/v1/kindle/send/{works['both'][0]}", headers=jh)   # no body at all: work id only
    assert r.status_code == 200, r.text
    assert len(srv.accepted) == 1
    msg = email.message_from_bytes(srv.accepted[0])
    assert msg["From"] == SENDER and msg["To"] == KINDLE
    parts = [p for p in msg.walk() if p.get_filename()]
    assert [(p.get_filename(), p.get_content_type()) for p in parts] == [("Both.epub", "application/epub+zip")]
    assert parts[0].get_payload(decode=True) == EPUB_BYTES


def test_a_work_without_epub_sends_its_pdf(world, relay):
    jane, jh, works = world
    _set_address(jane, jh)
    srv = relay(None); _configure(srv.port)
    r = jane.post(f"/api/v1/library/{works['pdf'][0]}/send/kindle", headers=jh)
    assert r.status_code == 200, r.text
    msg = email.message_from_bytes(srv.accepted[0])
    assert [(p.get_filename(), p.get_content_type()) for p in msg.walk() if p.get_filename()] == [("Only Pdf.pdf", "application/pdf")]


# 3. Work id only: the recipient never comes from the request body.
@pytest.mark.parametrize("route", ["/api/player/v1/kindle/send/{wid}", "/api/v1/library/{wid}/send/kindle"])
@pytest.mark.parametrize("field", ["to", "kindle_email", "recipient", "email"])
def test_send_endpoint_ignores_a_recipient_in_the_body(world, relay, route, field):
    jane, jh, works = world
    _set_address(jane, jh)
    srv = relay(None); _configure(srv.port)
    url = route.format(wid=works["both"][0])
    r = jane.post(url, json={field: "attacker@evil.test"}, headers=jh)
    assert r.status_code == 422, "an unknown field is refused, never used as the recipient"
    assert srv.accepted == []
    assert jane.post(url, headers=jh).status_code == 200
    assert [email.message_from_bytes(m)["To"] for m in srv.accepted] == [KINDLE]
    assert b"attacker@evil.test" not in b"".join(srv.accepted)


# 4. No EPUB or PDF: a clear error, nothing sent.
def test_a_work_with_no_epub_or_pdf_returns_a_clear_error_and_sends_nothing(world, monkeypatch):
    jane, jh, works = world
    _set_address(jane, jh)
    NoSMTP.opened = 0
    monkeypatch.setattr(devices.smtplib, "SMTP", NoSMTP)
    wid, assets = works["none"]
    for url, body in ((f"/api/player/v1/kindle/send/{wid}", None), (f"/api/v1/library/{wid}/send/kindle", None)):
        r = jane.post(url, json=body, headers=jh)
        assert r.status_code == 400 and r.json()["detail"] == "This book has no EPUB or PDF to send to a Kindle"
    # Naming the MOBI asset directly does not get around it.
    r = jane.post(f"/api/v1/library/{wid}/send/kindle", json={"asset_id": assets["mobi"]}, headers=jh)
    assert r.status_code == 400 and "only EPUB or PDF" in r.json()["detail"]
    assert NoSMTP.opened == 0


# 5. Oversize attachment: refused before any SMTP call.
def test_an_attachment_over_the_relay_limit_is_refused_before_any_smtp_call(world, monkeypatch, tmp_path):
    jane, jh, _ = world
    _set_address(jane, jh)
    monkeypatch.setattr(devices, "settings", dataclasses.replace(base_settings, kindle_max_attachment_mb=1))
    wid, _a = _work(tmp_path, "Huge", [("epub", b"x" * (1024 * 1024 + 1))])
    NoSMTP.opened = 0
    monkeypatch.setattr(devices.smtplib, "SMTP", NoSMTP)
    monkeypatch.setattr(devices.smtplib, "SMTP_SSL", NoSMTP)
    r = jane.post(f"/api/player/v1/kindle/send/{wid}", headers=jh)
    assert r.status_code == 400 and "Huge.epub is 1.0 MB; the mail relay takes attachments up to 1 MB" in r.json()["detail"]
    assert NoSMTP.opened == 0
    rows = _audit(wid)
    assert len(rows) == 1 and db.json_load(rows[0]["data_json"], {})["outcome"] == "rejected"


def test_the_size_limit_defaults_to_50_mb():
    assert base_settings.kindle_max_attachment_mb == 50 and devices.max_attachment_bytes() == 50 * 1024 * 1024


# 6. One audit record per send: user, work id, outcome, time; no full address, no content.
def test_each_send_writes_one_audit_record_without_address_or_content(world, relay):
    jane, jh, works = world
    _set_address(jane, jh)
    srv = relay(None); _configure(srv.port)
    wid = works["both"][0]
    for n in (1, 2):
        assert jane.post(f"/api/player/v1/kindle/send/{wid}", headers=jh).status_code == 200
        assert len(_audit(wid)) == n
    row = _audit(wid)[0]
    data = db.json_load(row["data_json"], {})
    jane_id = db.one("SELECT id FROM users WHERE username='jane'")["id"]
    assert data["user_id"] == jane_id and data["work_id"] == wid and row["work_id"] == wid
    assert data["outcome"] == "sent" and row["created_at"]
    blob = row["message"] + row["data_json"]
    assert KINDLE not in blob and "jane.doe" not in blob and data["to"] == "j***@kindle.com"
    assert "the epub content" not in blob and "Sent from" not in blob


def test_relay_log_lines_do_not_carry_the_full_address(world, relay, caplog):
    jane, jh, works = world
    _set_address(jane, jh)
    srv = relay("rcpt"); _configure(srv.port)
    with caplog.at_level(logging.DEBUG):
        r = jane.post(f"/api/player/v1/kindle/send/{works['both'][0]}", headers=jh)
    assert r.status_code == 424
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "mail delivery failed [recipient_refused]" in logged and KINDLE not in logged and "j***@kindle.com" in logged


# 7. 10 sends per hour by default, configurable; the 11th is a 429.
def test_rate_limit_default_is_ten_per_hour_and_the_eleventh_is_429(world, monkeypatch):
    jane, jh, works = world
    _set_address(jane, jh)
    assert player_api.KINDLE_SEND_BUDGET == 10 and player_api.KINDLE_SEND_WINDOW == 3600
    sent = []
    monkeypatch.setattr(devices, "deliver", lambda cfg, msg: sent.append(msg["To"]))
    now = [1_000_000.0]
    monkeypatch.setattr(auth_module, "_clock", lambda: now[0])
    url = f"/api/player/v1/kindle/send/{works['both'][0]}"
    for i in range(10):
        now[0] += 300   # ten sends spread over 50 minutes: all inside one hour
        assert jane.post(url, headers=jh).status_code == 200, i
    r = jane.post(url, headers=jh)
    assert r.status_code == 429 and r.headers["Retry-After"]
    assert len(sent) == 10
    now[0] += 3600
    assert jane.post(url, headers=jh).status_code == 200, "an hour later the budget is back"


def test_rate_limit_is_configurable(world, monkeypatch):
    jane, jh, works = world
    _set_address(jane, jh)
    monkeypatch.setattr(devices, "deliver", lambda cfg, msg: None)
    monkeypatch.setattr(player_api, "KINDLE_SEND_BUDGET", 3)
    url = f"/api/player/v1/kindle/send/{works['both'][0]}"
    assert [jane.post(url, headers=jh).status_code for _ in range(4)] == [200, 200, 200, 429]


def test_rate_limit_reads_the_environment():
    env = {**os.environ, "BOOKDOE_KINDLE_SENDS_PER_HOUR": "4", "BOOKDOE_KINDLE_MAX_ATTACHMENT_MB": "7"}
    out = subprocess.run([sys.executable, "-c", "from app import player_api; from app.services import devices; "
                          "print(player_api.KINDLE_SEND_BUDGET, devices.max_attachment_bytes())"],
                         cwd=Path(__file__).parent.parent, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split()[-2:] == ["4", str(7 * 1024 * 1024)]


# 8. SMTP unavailable: a visible error, an audit row with outcome failed, and the UI shows it.
def test_smtp_unavailable_returns_an_error_and_audits_failed(world):
    jane, jh, works = world
    _set_address(jane, jh)
    probe = socket.socket(); probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]; probe.close()
    _configure(port)
    wid = works["both"][0]
    r = jane.post(f"/api/player/v1/kindle/send/{wid}", headers=jh)
    assert r.status_code == 424 and r.json()["detail"] == f"Could not reach the mail server 127.0.0.1:{port}: connection refused"
    rows = _audit(wid)
    assert len(rows) == 1
    data = db.json_load(rows[0]["data_json"], {})
    assert data["outcome"] == "failed" and data["reason"] == "unreachable"


def test_both_uis_show_the_send_error():
    static = Path(__file__).parent.parent / "app" / "static"
    player = (static / "player.js").read_text()
    assert "catch (er) { toast(er.message, 'bad', 7000);" in player
    app_js = (static / "app.js").read_text()
    assert "catch(er){ toast(er.message,'bad'); }" in app_js[app_js.index("async function sendToKindle"):]
    assert "['epub','pdf'].includes(" in app_js, "the management button only shows for an EPUB or PDF"
