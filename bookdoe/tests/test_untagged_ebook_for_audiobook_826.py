"""An untagged usenet epub (Sea Monsters, 10.4 MB) is not grabbed for the audiobook item (issue #826)."""
from __future__ import annotations

import pytest

from app import db
from app.integrations import indexers
from app.services import downloads, migration, releases

import helpers
from test_download_cancel import _client_row
from test_import_idempotent import add_root, prepare_import

TITLE = "Mary Pope Osborne- Magic Tree House 17, Sea Monsters"
SIZE = int(10.4 * 1024 * 1024)
PROFILE = {"min_size_mb": 10, "max_size_mb": 50000}


def _work(pages=None):
    work_id = migration._find_or_create_stub({"title": "Sea Monsters", "author": "Mary Pope Osborne", "identifiers": {}})
    if pages:
        with db.tx() as conn:
            conn.execute("INSERT INTO editions(id,work_id,pages,created_at,updated_at) VALUES (?,?,?,?,?)", (db.uid(), work_id, pages, db.now(), db.now()))
    return work_id


def _score(work_id, kind, **extra):
    release = {"guid": "g-sea", "title": TITLE, "download_url": "x", "size": SIZE, **extra}
    return releases.score_release(work_id, kind, release, PROFILE)[2]


@pytest.mark.parametrize("cats", [[7020], ["7000", "7020"], [{"id": 7020, "name": "Books/EBook"}]])
def test_ebook_category_rejected_for_audiobook(cats):
    assert any("category says ebook" in r for r in _score(_work(), "audiobook", categories=cats))
    assert not any("category" in r for r in _score(_work(), "ebook", categories=cats))


def test_audiobook_category_rejected_for_ebook_and_kept_for_audiobook():
    assert any("category says audiobook" in r for r in _score(_work(), "ebook", categories=["3030"]))
    assert _score(_work(), "audiobook", categories=["3030"]) == []


def test_untagged_release_under_per_hour_floor_is_rejected_for_audiobook():
    work_id = _work(pages=105)   # 3 hours at the reading pace: floor 3 x 10 MB = 30 MB
    rejected = _score(work_id, "audiobook", categories=[])
    assert any("below the 30.0 MB audiobook floor" in r for r in rejected)
    assert _score(work_id, "ebook", categories=[]) == []   # the same release is fine as an ebook


def test_issue_scenario_work_without_length_rejected_for_audiobook_kept_for_ebook():
    work_id = _work()   # no duration, no pages
    assert any("no known length" in r for r in _score(work_id, "audiobook", categories=[]))
    assert _score(work_id, "ebook", categories=[]) == []
    assert _score(work_id, "audiobook", title=TITLE + " 64 kbps") == []


def test_audio_evidence_skips_the_floor():
    work_id = _work(pages=105)
    assert _score(work_id, "audiobook", title=TITLE + " 64 kbps") == []
    assert _score(work_id, "audiobook", title=TITLE + " [M4B]") == []
    assert _score(work_id, "audiobook", title=TITLE + " 2h 30m") == []


def _release_row(work_id, kind, rid=None):
    rid = rid or db.uid()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO releases(id,work_id,asset_kind,indexer_guid,protocol,raw_title,download_url,rejected,score,created_at) VALUES (?,?,?,?,?,?,?,0,97,?)",
            (rid, work_id, kind, "g-sea", "usenet", TITLE, "http://idx.test/1", db.now()),
        )
    return rid


def _download(work_id, asset, rid, client, state, error=None):
    did = db.uid()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO downloads(id,work_id,asset_id,release_id,client_id,client_download_id,state,protocol,source_title,progress,added_at,updated_at,error)"
            " VALUES (?,?,?,?,?,?,?,'usenet',?,1,?,?,?)",
            (did, work_id, asset, rid, client, did, state, TITLE, db.now(), db.now(), error),
        )
    return did


def test_release_imported_for_the_ebook_is_never_scored_for_the_audiobook():
    work_id = _work()
    ebook = helpers.want(work_id, "ebook")
    _download(work_id, ebook, _release_row(work_id, "ebook"), _client_row("sabnzbd"), "imported")
    assert any("already imported for the ebook" in r for r in _score(work_id, "audiobook", categories=["3030"]))
    assert not any("already imported" in r for r in _score(work_id, "ebook"))


def test_audiobook_import_of_an_epub_only_payload_does_not_blocklist(tmp_path):
    work_id = _work()
    audio = helpers.want(work_id, "audiobook")
    add_root(tmp_path / "audio", "managed", "audiobook")
    rid = _release_row(work_id, "audiobook")
    did = _download(work_id, audio, rid, _client_row("sabnzbd"), "completed")
    prepare_import(tmp_path, did, ["Mary Pope Osborne- Magic Tree House 17, Sea Monsters.epub"])
    with pytest.raises(ValueError, match="No supported media files"):
        downloads.import_completed(did)
    assert db.one("SELECT COUNT(*) n FROM blocklist")["n"] == 0
    assert db.one("SELECT status FROM media_assets WHERE id=?", (audio,))["status"] == "missing"
    # The ebook search is not blocked; the audiobook one skips the release that held no audio.
    assert _score(work_id, "ebook") == []
    assert any("held no audiobook files" in r for r in _score(work_id, "audiobook", categories=["3030"]))


NEWZNAB_XML = f"""<?xml version="1.0"?><rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>
<item><title>{TITLE}</title><guid>g-sea</guid><link>http://idx.test/1</link>
<category>Books &gt; EBook</category>
<enclosure url="http://idx.test/1.nzb" length="{SIZE}" type="application/x-nzb"/>
<newznab:attr name="category" value="7000"/><newznab:attr name="category" value="7020"/>
<newznab:attr name="size" value="{SIZE}"/></item></channel></rss>""".encode()


def test_newznab_item_categories_flow_through_the_parser_to_scoring(monkeypatch):
    class Resp:
        content = NEWZNAB_XML
        def raise_for_status(self): pass
    monkeypatch.setattr(indexers.httpx, "get", lambda *a, **k: Resp())
    [item] = indexers._search_newznab({"kind": "newznab", "base_url": "http://idx.test", "api_key_enc": None}, {"q": "sea monsters"})
    assert item["categories"] == ["7000", "7020"]
    work_id = _work()
    assert any("category says ebook" in r for r in releases.score_release(work_id, "audiobook", item, PROFILE)[2])
    assert releases.score_release(work_id, "ebook", item, PROFILE)[2] == []
