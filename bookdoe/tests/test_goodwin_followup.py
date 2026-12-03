"""Issue #909: orphan work matches its series book, refresh errors name the host, prune takes an admin bearer key."""
import dataclasses

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app.config import settings
from app.services import monitoring, provider_browse
from test_author_merge import _author, _work


def test_authorless_work_with_leading_article_matches_series_book():
    a = _author("Nathan Dylan Goodwin")
    other = _work(a, "Spyglass File")  # Goodwin's own, not in the series
    orphan, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,monitored,added_at,updated_at) VALUES (?,?,?,?,?,?)", (orphan, "The Spyglass File", "Spyglass File", 0, t, t))
    book = {"id": "p4", "title": "The Spyglass File", "contributors": [{"name": "Nathan Dylan Goodwin", "role": "author"}]}
    assert provider_browse.match_library([book])["p4"] in {orphan, other}
    # with only the orphan present the book is no longer missing from the series
    with db.tx() as c:
        c.execute("DELETE FROM work_contributors WHERE work_id=?", (other,))
        c.execute("DELETE FROM works WHERE id=?", (other,))
    assert provider_browse.match_library([book]) == {"p4": orphan}


def test_refresh_error_names_the_host(monkeypatch):
    a = _author("Nathan Dylan Goodwin", "or-1")
    monitoring.set_author_monitor(a, policy="all", ebook=False, audiobook=True)

    def boom(*args, **kw):
        raise httpx.ConnectError("[Errno -2] Name or service not known", request=httpx.Request("GET", "http://openreads:8790/api/v2/x"))
    monkeypatch.setattr(monitoring.metadata, "contributor_works", boom)
    with pytest.raises(httpx.ConnectError):
        monitoring.refresh_author(a)
    err = db.one("SELECT last_error FROM author_monitors WHERE contributor_id=?", (a,))["last_error"]
    assert "Name or service not known" in err and "openreads:8790" in err


def test_prune_dry_run_with_admin_bearer_key(monkeypatch):
    replaced = dataclasses.replace(settings, auth_mode="oidc")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    uid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO users(id,username,email,is_admin,auth_source,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", (uid, "ada", "k@example.com", 1, "oidc", t, t))
    _, raw = auth_module.create_api_key(uid, "overseer", ["admin"])
    a = _author("Nathan Dylan Goodwin")
    _work(a, "Hastings Through Time", language="eng", wanted=True)
    monitoring.set_author_monitor(a, policy="all", ebook=False, audiobook=True, series_only=True)
    h = {"Authorization": f"Bearer {raw}"}
    with TestClient(main_module.app) as c:
        r = c.post(f"/api/v1/authors/{a}/prune", headers=h, json={})
        assert r.status_code == 200 and r.json()["dry_run"] is True
        assert [w["title"] for w in r.json()["unwanted"]] == ["Hastings Through Time"]
        assert c.post(f"/api/v1/authors/{a}/prune", headers=h, json={"dry_run": False}).status_code == 200
        assert c.post(f"/api/v1/authors/{a}/prune", headers=h, json={}).json()["unwanted"] == []
