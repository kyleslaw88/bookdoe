"""OPDS 1.2 catalog (#409): the /opds navigation root, browse feeds by author, series,
tag and recent additions, publication feeds with covers and descriptions, OpenSearch
search, and the authentication every route requires."""
import base64
import dataclasses
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from app import auth as auth_module
from app import db
from app import main as main_module
from app.config import settings as base_settings
from app.services import covers, migration, tagging

import helpers
from test_player_api import _root, player_api

app = main_module.app
PW = "a-very-long-ada-password"
ATOM = "http://www.w3.org/2005/Atom"
NS = {"a": ATOM, "dc": "http://purl.org/dc/terms/", "os": "http://a9.com/-/spec/opensearch/1.1/",
      "thr": "http://purl.org/syndication/thread/1.0"}
ACQ = "http://opds-spec.org/acquisition"
NAV_TYPE = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition"


def _basic(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def _book(tmp_path, title, author, *, kind="ebook", ext="epub", description=None, added_at=None):
    _root(tmp_path, kind)
    wid = migration._find_or_create_stub({"title": title, "author": author, "identifiers": {}})
    aid = helpers.own(wid, kind, ext)
    p = tmp_path / f"{title}.{ext}"
    p.write_bytes(b"PK\x03\x04 " + title.encode())
    fid, t = db.uid(), db.now()
    with db.tx() as conn:
        conn.execute("INSERT INTO media_files(id,asset_id,path,size_bytes,embedded_json,adopted,managed,missing,discovered_at)"
                     " VALUES (?,?,?,?,'{}',1,0,0,?)", (fid, aid, str(p), p.stat().st_size, t))
        conn.execute("UPDATE works SET description=?,added_at=COALESCE(?,added_at),updated_at=? WHERE id=?",
                     (description, added_at, 1700000000.0, wid))
    return wid, fid


@pytest.fixture
def lib(monkeypatch, tmp_path):
    replaced = dataclasses.replace(base_settings, auth_mode="local", public_url="http://books.example.test")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    monkeypatch.setattr(player_api, "settings", replaced)
    auth_module._throttle.clear()
    auth_module._opds_cache.clear()
    with TestClient(app):
        uid = auth_module.create_local_user("ada", PW)
        dune, dune_file = _book(tmp_path, "Dune", "Frank Herbert", description="Spice & sandworms on Arrakis.", added_at=1000.0)
        messiah, _ = _book(tmp_path, "Dune Messiah", "Frank Herbert", description="Paul rules.", added_at=2000.0)
        hobbit, _ = _book(tmp_path, "The Hobbit", "J. R. R. Tolkien", description="There and back again.", added_at=3000.0)
        audio, _ = _book(tmp_path, "Neuromancer", "William Gibson", kind="audiobook", ext="m4b", added_at=4000.0)
        # A work with no file never appears in OPDS.
        migration._find_or_create_stub({"title": "Ghost Book", "author": "Nobody Atall", "identifiers": {}})
        t = db.now()
        sid = db.uid()
        with db.tx() as conn:
            conn.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, "Dune Chronicles", t, t))
            conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (messiah, sid, "2"))
            conn.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (dune, sid, "1"))
        tag = tagging.create_tag("Classics")
        tagging.add_tag(hobbit, tag)
        cover = covers.cover_file(dune)
        cover.parent.mkdir(parents=True, exist_ok=True)
        cover.write_bytes(b"\x89PNG\r\n\x1a\n fake")
        with db.tx() as conn:
            conn.execute("INSERT INTO cover_cache(work_id,status,content_type,size_bytes,updated_at) VALUES (?,'cached','image/png',10,?)",
                         (dune, t))
        yield {"uid": uid, "dune": dune, "dune_file": dune_file, "messiah": messiah, "hobbit": hobbit, "audio": audio,
               "series": sid, "tag": tag, "client": TestClient(app, headers=_basic("ada", PW))}


def _feed(r):
    assert r.status_code == 200, r.text
    root = ET.fromstring(r.content)
    assert root.tag == f"{{{ATOM}}}feed"
    return root


def _titles(root):
    return [e.find("a:title", NS).text for e in root.findall("a:entry", NS)]


def _entry(root, title):
    return next(e for e in root.findall("a:entry", NS) if e.find("a:title", NS).text == title)


def _sub(entry):
    return entry.find("a:link[@rel='subsection']", NS).get("href")


def test_root_is_an_opds_navigation_feed_listing_libraries_and_categories(lib):
    r = lib["client"].get("/opds")
    assert r.headers["content-type"] == NAV_TYPE
    root = _feed(r)
    assert root.find("a:id", NS).text == "http://books.example.test/opds"
    assert root.find("a:updated", NS).text
    assert _titles(root) == ["All books", "Ebooks", "Audiobooks", "Authors", "Series", "Tags", "Recently added"]
    counts = {t: _entry(root, t).find("a:link", NS).get("{http://purl.org/syndication/thread/1.0}count")
              for t in ("All books", "Ebooks", "Audiobooks")}
    assert counts == {"All books": "4", "Ebooks": "3", "Audiobooks": "1"}
    assert _sub(_entry(root, "Ebooks")).endswith("/opds/publications?kind=ebook")
    assert _entry(root, "Authors").find("a:link", NS).get("type") == NAV_TYPE
    rels = {l.get("rel"): l.get("href") for l in root.findall("a:link", NS)}
    assert rels["start"].endswith("/opds") and rels["search"].endswith("/opds/search.xml")


def test_navigation_feed_has_category_links(lib):
    root = _feed(lib["client"].get("/opds/navigation"))
    assert _titles(root) == ["Authors", "Series", "Tags", "Recently added"]
    hrefs = [_sub(e) for e in root.findall("a:entry", NS)]
    assert [h.rsplit("/", 1)[1] for h in hrefs] == ["author", "series", "tag", "recent"]


def test_author_navigation_lists_authors_with_downloadable_works(lib):
    root = _feed(lib["client"].get("/opds/navigation/author"))
    assert _titles(root) == ["Frank Herbert", "J. R. R. Tolkien", "William Gibson"]  # Ghost Book has no file
    herbert = _entry(root, "Frank Herbert")
    assert herbert.find("a:content", NS).text == "2 books"
    assert root.find("os:totalResults", NS).text == "3"
    sub = _feed(lib["client"].get(_sub(herbert).replace("http://testserver", "")))
    assert sorted(_titles(sub)) == ["Dune", "Dune Messiah"]
    assert sub.find("a:title", NS).text == "Frank Herbert"


def test_series_navigation_lists_series_in_reading_order(lib):
    root = _feed(lib["client"].get("/opds/navigation/series"))
    assert _titles(root) == ["Dune Chronicles"]
    sub = _feed(lib["client"].get(f"/opds/publications?series_id={lib['series']}"))
    assert _titles(sub) == ["Dune", "Dune Messiah"]


def test_tag_navigation_and_tag_feed(lib):
    root = _feed(lib["client"].get("/opds/navigation/tag"))
    assert _titles(root) == ["Classics"]
    sub = _feed(lib["client"].get(_sub(_entry(root, "Classics")).replace("http://testserver", "")))
    assert _titles(sub) == ["The Hobbit"]


def test_recent_feed_lists_newest_additions_first(lib):
    r = lib["client"].get("/opds/navigation/recent")
    assert r.headers["content-type"] == ACQ_TYPE
    assert _titles(_feed(r)) == ["Neuromancer", "The Hobbit", "Dune Messiah", "Dune"]


def test_unknown_navigation_facet_is_404(lib):
    assert lib["client"].get("/opds/navigation/publisher").status_code == 404


def test_publications_feed_has_work_entries(lib):
    r = lib["client"].get("/opds/publications")
    assert r.headers["content-type"] == ACQ_TYPE
    root = _feed(r)
    assert _titles(root) == ["Dune", "Dune Messiah", "Neuromancer", "The Hobbit"]
    assert root.find("os:totalResults", NS).text == "4"


def test_publication_entries_carry_title_author_updated_and_download_link(lib):
    root = _feed(lib["client"].get("/opds/publications"))
    for e in root.findall("a:entry", NS):
        assert e.find("a:title", NS).text
        assert e.find("a:author/a:name", NS).text
        assert e.find("a:updated", NS).text == "2023-11-14T22:13:20Z"
        acq = e.findall(f"a:link[@rel='{ACQ}']", NS)
        assert acq and all("/opds/files/" in l.get("href") for l in acq)
    dune = _entry(root, "Dune")
    assert dune.find("a:author/a:name", NS).text == "Frank Herbert"
    link = dune.find(f"a:link[@rel='{ACQ}']", NS)
    assert link.get("href") == f"http://testserver/opds/files/{lib['dune_file']}"
    assert link.get("type") == "application/epub+zip"


def test_download_link_requires_authentication_and_serves_the_file(lib):
    path = f"/opds/files/{lib['dune_file']}"
    assert TestClient(app).get(path).status_code == 401
    r = lib["client"].get(path)
    assert r.status_code == 200 and r.content == b"PK\x03\x04 Dune"


def test_publication_entries_include_description_and_cover_links(lib):
    root = _feed(lib["client"].get("/opds/publications"))
    dune = _entry(root, "Dune")
    summary = dune.find("a:summary", NS)
    assert summary.text == "Spice & sandworms on Arrakis." and summary.get("type") == "text"
    image = dune.find("a:link[@rel='http://opds-spec.org/image']", NS)
    thumb = dune.find("a:link[@rel='http://opds-spec.org/image/thumbnail']", NS)
    assert image.get("href") == f"http://testserver/opds/covers/{lib['dune']}" == thumb.get("href")
    assert image.get("type") == "image/png"
    # A work without cached art has no image link rather than a broken one.
    assert _entry(root, "The Hobbit").find("a:link[@rel='http://opds-spec.org/image']", NS) is None
    r = lib["client"].get(f"/opds/covers/{lib['dune']}")
    assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
    assert TestClient(app).get(f"/opds/covers/{lib['dune']}").status_code == 401
    assert lib["client"].get(f"/opds/covers/{lib['hobbit']}").status_code == 404


def test_kind_filter_lists_one_library(lib):
    assert _titles(_feed(lib["client"].get("/opds/publications?kind=audiobook"))) == ["Neuromancer"]
    assert lib["client"].get("/opds/publications?kind=podcast").status_code == 422


def test_search_matches_title_author_and_description(lib):
    c = lib["client"]
    r = c.get("/opds/search?q=test")
    assert r.headers["content-type"] == ACQ_TYPE
    assert _titles(_feed(r)) == []
    assert _titles(_feed(c.get("/opds/search?q=messiah"))) == ["Dune Messiah"]        # title
    assert _titles(_feed(c.get("/opds/search?q=tolkien"))) == ["The Hobbit"]          # author
    assert _titles(_feed(c.get("/opds/search?q=sandworms"))) == ["Dune"]              # description
    assert _titles(_feed(c.get("/opds/search?q=%25"))) == []                          # LIKE wildcards are literal
    assert c.get("/opds/search").status_code == 422


def test_search_matches_a_test_title(lib, tmp_path):
    _book(tmp_path, "A Test of Wills", "Charles Todd")
    root = _feed(lib["client"].get("/opds/search?q=test"))
    assert _titles(root) == ["A Test of Wills"]
    assert root.find("a:link[@rel='self']", NS).get("href").endswith("/opds/search?q=test&limit=50")


def test_opensearch_description_points_at_search(lib):
    r = lib["client"].get("/opds/search.xml")
    assert r.status_code == 200 and r.headers["content-type"] == "application/opensearchdescription+xml"
    root = ET.fromstring(r.content)
    url = root.find("{http://a9.com/-/spec/opensearch/1.1/}Url")
    assert url.get("template") == "http://testserver/opds/search?q={searchTerms}"


def test_paging_links(lib):
    root = _feed(lib["client"].get("/opds/publications?limit=2"))
    assert _titles(root) == ["Dune", "Dune Messiah"]
    nxt = root.find("a:link[@rel='next']", NS).get("href")
    assert nxt.endswith("/opds/publications?limit=2&offset=2")
    page2 = _feed(lib["client"].get(nxt.replace("http://testserver", "")))
    assert _titles(page2) == ["Neuromancer", "The Hobbit"]
    assert page2.find("a:link[@rel='next']", NS) is None
    assert page2.find("a:link[@rel='previous']", NS).get("href").endswith("/opds/publications?limit=2")


OPDS_ROUTES = ["/opds", "/opds/navigation", "/opds/navigation/author", "/opds/navigation/series",
               "/opds/navigation/tag", "/opds/navigation/recent", "/opds/publications", "/opds/search?q=test",
               "/opds/search.xml"]


def test_unauthenticated_requests_get_401(lib):
    anon = TestClient(app)
    for path in OPDS_ROUTES:
        r = anon.get(path)
        assert r.status_code == 401, path
        assert r.headers["www-authenticate"].startswith("Basic"), path
    assert anon.get("/opds", headers=_basic("ada", "wrong-password-xx")).status_code == 401


def test_api_key_as_basic_password_and_bearer_both_work(lib):
    _, raw = auth_module.create_api_key(lib["uid"], "reader")
    for headers in (_basic("anything", raw), {"Authorization": f"Bearer {raw}"}):
        for path in OPDS_ROUTES:
            assert TestClient(app).get(path, headers=headers).status_code == 200, path


def test_kid_only_sees_visible_works_in_every_feed(lib):
    auth_module.create_local_user("kid", "a-very-long-kid-password", is_admin=False, access_scope="kids")
    tagging.add_tag(lib["hobbit"], tagging.create_tag(tagging.KIDS_TAG_NAME))
    kid = TestClient(app, headers=_basic("kid", "a-very-long-kid-password"))
    assert _titles(_feed(kid.get("/opds/publications"))) == ["The Hobbit"]
    assert _titles(_feed(kid.get("/opds/navigation/author"))) == ["J. R. R. Tolkien"]
    assert _titles(_feed(kid.get("/opds/navigation/series"))) == []
    assert _titles(_feed(kid.get("/opds/search?q=dune"))) == []
    assert _titles(_feed(kid.get(f"/opds/publications?author_id=x"))) == []
    root = _feed(kid.get("/opds"))
    assert _entry(root, "All books").find("a:link", NS).get("{http://purl.org/syndication/thread/1.0}count") == "1"
    assert kid.get(f"/opds/covers/{lib['dune']}").status_code == 404
