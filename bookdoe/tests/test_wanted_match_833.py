"""#833: Magic Tree House releases the wanted search discarded (nested notes, singular series words, LIT, punctuation,
initials, scene names) and the series packs it never asked for."""
import pytest

from app import db
from app.integrations import downloaders, indexers
from app.services import importer, migration, packs, releases, scheduler, wanted_search

import helpers
from test_audio_packs import CHAPTERS, PACK, _client_row
from test_import_idempotent import add_root, prepare_import

MPO = "Mary Pope Osborne"
MM = "Magic Tree House: Merlin Missions"
MTH = "Magic Tree House"


def m(work, rel, series=None, kind=None, authors=(MPO,)):
    return wanted_search.release_match(work, list(authors), rel, series, kind)


@pytest.mark.parametrize("work,rel", [
    ("A Big Day for Baseball (Magic Tree House (R))", "A Big Day for Baseball by Mary Pope Osborne [ENG / EPUB] [VIP]"),
    ("A Big Day for Baseball (Magic Tree House (R))", "A Big Day for Baseball by Mary Pope Osborne [ENG / M4B] [VIP]"),
    ("Warriors in Winter (Magic Tree House (R))", "Warriors in Winter by Mary Pope Osborne [ENG / EPUB]"),
    ("Warriors in Winter (Magic Tree House (R))", "Warriors in Winter by Mary Pope Osborne [ENG / M4B] [VIP]"),
])
def test_nested_parenthetical_is_stripped(work, rel):
    assert m(work, rel) == ("exact", ())


@pytest.mark.parametrize("work,pos,rel", [
    ("Carnival at Candlelight", 5, "Mary Pope Osborne - Magic Tree House 33 - Merlin Mission 05 - Carnival At Candlelight"),
    ("Carnival at Candlelight", 5, "Mary Pope Osborne- Magic Tree House 33, Carnival at Candlelight; A Merlin Mission"),
    ("Moonlight on the Magic Flute", 6, "Mary Pope Osborne- Magic Tree House 41, Moonlight on the Magic Flute; A Merlin Mission"),
    ("Soccer on Sunday", 24, "Mary.Pope.Osborne-[Magic.Tree.House.52-Merlin.Mission.24]-Soccer.on.Sunday.(retail).(epub)"),
    ("Haunted Castle on Hallows Eve", 2, "Mary Pope Osborne - Magic Tree House 30 - Merlin Missions 02 - Haunted Castle On Hallows Eve"),
    ("Carnival at Candlelight", 5, "Mary Pope Osborne- Magic Tree House 33, Carnival at Candlelight - A Merlin Mission"),
])
def test_singular_series_word_and_trailing_series_note(work, pos, rel):
    assert m(work, rel, [{"name": MM, "position": pos}]) == ("exact", ())


def test_singular_plural_for_fact_trackers():
    ft = [{"name": "Magic Tree House Fact Tracker", "position": 17}]
    assert m("Sea Monsters", "Mary Pope Osborne- Magic Tree House 17, Fact Trackers; Sea Monsters", ft) == ("exact", ())
    assert m("Sea Monsters", "Mary Pope Osborne - Magic Tree House 17 - Fact Trackers 17 - Sea Monsters", ft) == ("exact", ())


@pytest.mark.parametrize("work,rel", [
    ("Dinosaurs", "Mary Pope Osborne - Magic Tree House - Dinosaurs Before Dark"),
    ("Carnival at Candlelight", "Mary Pope Osborne - Magic Tree House 33 - Merlin Mission 05 - Night of the Ninjas"),
    ("Carnival at Candlelight", "Mary Pope Osborne- Magic Tree House 33, Night of the Ninjas; A Merlin Mission"),
    ("Carnival at Candlelight", "Mary Pope Osborne- Magic Tree House 33, Carnival at Candlelight; A Different Series"),
])
def test_series_prefix_still_needs_the_exact_title(work, rel):
    assert m(work, rel, [{"name": MM, "position": 5}]) is None


def test_graphic_novel_work_still_rejects_the_plain_novel():
    assert m("Midnight on the Moon (Graphic Novel)", "Midnight on the Moon by Mary Pope Osborne [ENG / EPUB]") is None


def test_lit_is_a_format_word():
    assert m("A Crazy Day with Cobras", "A Crazy Day with Cobras by Mary Pope Osborne [ENG / EPUB LIT MOBI]") == ("exact", ())
    for fmt in ("LRF", "FB2", "PRC", "PDB", "AZW4", "CBZ", "CBR"):
        assert m("A Crazy Day with Cobras", f"A Crazy Day with Cobras by Mary Pope Osborne [ENG / EPUB {fmt}]") == ("exact", ())


def _work(title, series=None):
    return migration._find_or_create_stub({"title": title, "author": MPO, "identifiers": {}})


@pytest.mark.parametrize("title,expect", [
    ("Good morning, gorillas", "Good morning gorillas"),
    ("Abe Lincoln at last!", "Abe Lincoln at last"),
    ("Who's That? \"Quoted\"; here: now", "Who's That Quoted here now"),
])
def test_query_has_no_punctuation_and_the_punctuated_form_is_not_sent(title, expect):
    qs = [p["q"] for p in releases.query_plan(_work(title), "ebook")]
    assert qs == [f"{MPO} {expect}", expect]


@pytest.mark.parametrize("rel", [
    "Narwhal on a Sunny Night by Mary Pope Osborne, A G Ford [ENG / EPUB] [VIP]",
    "Narwhal on a Sunny Night by Mary Pope Osborne, A. G. Ford [ENG / EPUB]",
    "Narwhal on a Sunny Night by Mary Pope Osborne, J.K. Smith [ENG / EPUB]",
    "Mary.Pope.Osborne.Magic.Tree.House.Narwhal.on.a.Sunny.Night.2020.RETAiL.ePub.eBook-VENTOLiN",
])
def test_initial_coauthors_and_scene_names(rel):
    assert m("Narwhal on a Sunny Night", rel, [{"name": MTH, "position": 1}], authors=(MPO, "Unknown")) == ("exact", ())


def test_a_coauthor_with_a_different_book_is_still_rejected():
    assert m("Narwhal on a Sunny Night", "Narwhal on the Moon by Mary Pope Osborne, A G Ford [ENG / EPUB]") is None


# ---- packs ----

def _series_work(title, position, sid=None):
    wid = migration._find_or_create_stub({"title": title, "author": MPO, "identifiers": {}})
    t = db.now()
    with db.tx() as c:
        if not db.one("SELECT 1 x FROM series WHERE id=?", (sid,)):
            c.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, MTH, t, t))
        c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, str(position)))
    return wid


def _indexer(calls, items):
    iid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO indexers(id,name,kind,base_url,enabled,priority,created_at,updated_at) VALUES (?,?,?,?,1,1,?,?)", (iid, "idx", "torznab", "http://idx.test", t, t))
    return iid


def test_pack_queries_are_sent_once_per_series_and_only_the_pack_is_offered(monkeypatch):
    sid = db.uid()
    w2, w4 = _series_work("The Knight at Dawn", 2, sid), _series_work("Pirates Past Noon", 4, sid)
    iid = _indexer(None, None)
    calls = []

    def fake_search(indexer, plan):
        calls.append(plan["q"])
        return [{"guid": "p1", "title": PACK, "download_url": "http://idx.test/p", "size": 164_000_000, "protocol": "torrent"},
                {"guid": "p2", "title": "Magic Tree House Books 1-8", "download_url": "http://idx.test/q", "size": 83_000_000, "protocol": "usenet"}]

    monkeypatch.setattr(indexers, "search", fake_search)
    cache = {}
    got2 = releases.pack_search(w2, "audiobook", cache)
    got4 = releases.pack_search(w4, "audiobook", cache)
    assert calls == [f"{MTH} books", f"{MTH} collection"]   # one pair of queries for the series, not per book
    assert [r["title"] for r in got2] == [PACK] and [r["title"] for r in got4] == [PACK]
    assert releases.pack_search(w2, "ebook", cache) == []


def test_wanted_search_asks_for_packs_when_nothing_else_is_acceptable_and_grabs_one_pack(monkeypatch):
    sid = db.uid()
    w2, w4 = _series_work("The Knight at Dawn", 2, sid), _series_work("Pirates Past Noon", 4, sid)
    for w in (w2, w4):
        helpers.want(w, "audiobook")
    _client_row("transmission")
    _indexer(None, None)
    adds, qs = [], []
    monkeypatch.setattr(downloaders, "add", lambda c, rel: adds.append(rel["raw_title"]) or {"ok": True, "id": f"h{len(adds)}"})

    def fake_search(indexer, plan):
        qs.append(plan["q"])
        if "books" in plan["q"] or "collection" in plan["q"]:
            return [{"guid": "p1", "title": PACK, "download_url": "http://idx.test/p", "size": 164_000_000, "protocol": "torrent"}]
        return []

    monkeypatch.setattr(indexers, "search", fake_search)
    res = wanted_search.run()
    assert adds == [PACK]   # one download for both wanted books
    assert res["grabbed"] == 1
    assert qs.count(f"{MTH} books") == 1 and qs.count(f"{MTH} collection") == 1


def test_import_of_a_pack_also_files_the_other_wanted_books(tmp_path, monkeypatch):
    sid = db.uid()
    w2, w3 = _series_work("The Knight at Dawn", 2, sid), _series_work("Mummies in the Morning", 3, sid)
    a2, a3 = helpers.want(w2, "audiobook"), helpers.want(w3, "audiobook")
    cid = _client_row("transmission")
    rid = db.uid()
    with db.tx() as conn:
        conn.execute("INSERT INTO releases(id,work_id,asset_kind,indexer_guid,protocol,raw_title,download_url,rejected,score,created_at) VALUES (?,?,?,?,?,?,?,0,90,?)",
                     (rid, w2, "audiobook", "gp", "torrent", PACK, "http://idx.test/1", db.now()))
        did, t = db.uid(), db.now()
        conn.execute("INSERT INTO downloads(id,work_id,asset_id,release_id,client_id,client_download_id,state,protocol,source_title,progress,added_at,updated_at)"
                     " VALUES (?,?,?,?,?,?,'completed','torrent',?,1,?,?)", (did, w2, a2, rid, cid, "hash", PACK, t, t))
    add_root(tmp_path / "audio", "managed", "audiobook")
    prepare_import(tmp_path, did, ["Magic Tree House Collection Books 1-8.m4b"], {"Magic Tree House Collection Books 1-8.m4b": b"PACKAUDIO" * 100})
    monkeypatch.setattr(packs, "probe_chapters", lambda p: (CHAPTERS, 900.0))
    cuts = []

    def fake_cut(s, dest, cut, title):
        cuts.append(title)
        dest.write_bytes(b"BOOK" * 40)

    monkeypatch.setattr(packs, "cut_book", fake_cut)
    importer_result = __import__("app.services.downloads", fromlist=["x"]).import_completed(did)
    assert importer_result["files"]
    assert sorted(cuts) == ["Mummies in the Morning", "The Knight at Dawn"]
    for aid in (a2, a3):
        assert db.one("SELECT status FROM media_assets WHERE id=?", (aid,))["status"] == "owned"
        assert db.one("SELECT COUNT(*) n FROM media_files WHERE asset_id=?", (aid,))["n"] == 1
