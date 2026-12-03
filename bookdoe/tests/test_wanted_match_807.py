"""#807: correct releases the wanted search used to discard (VIP tag, parent series, co-authors, pairs, aka, series notes)."""
import pytest

from app import db
from app.services import migration, pairs, releases, wanted_search

MPO = "Mary Pope Osborne"
MTH = "Magic Tree House"
MM = "Magic Tree House: Merlin Missions"
FT = "Magic Tree House Fact Tracker"


def m(work, authors, rel, series=None, kind=None):
    return wanted_search.release_match(work, authors, rel, series, kind)


@pytest.mark.parametrize("work,rel,kind", [
    ("Hurricane heroes in Texas", "Hurricane Heroes in Texas by Mary Pope Osborne [ENG / M4B] [VIP]", "audiobook"),
    ("Late Lunch with Llamas", "Late Lunch with Llamas by Mary Pope Osborne [ENG / M4B] [VIP]", "audiobook"),
    ("Time of the Turtle King", "Time of the Turtle King by Mary Pope Osborne [ENG / EPUB] [VIP]", "ebook"),
    ("Late Lunch with Llamas", "Late Lunch with Llamas by Mary Pope Osborne [ENG / M4B] [FREELEECH]", "audiobook"),
])
def test_vip_and_freeleech_are_noise(work, rel, kind):
    assert m(work, [MPO], rel, kind=kind) == ("exact", ())


@pytest.mark.parametrize("work,series,rel", [
    ("Christmas in Camelot", [{"name": MM, "position": 1}], "Mary Pope Osborne - Magic Tree House 29 - Merlin Missions 01 - Christmas In Camelot"),
    ("Haunted Castle on Hallows Eve", [{"name": MM, "position": 2}], "Mary Pope Osborne - Magic Tree House 30 - Merlin Missions 02 - Haunted Castle On Hallows Eve"),
    ("Sea Monsters", [{"name": FT, "position": 17}], "Mary Pope Osborne- Magic Tree House 17, Sea Monsters"),
    ("Snow Leopards and Other Wild Cats", [{"name": FT, "position": 30}], "Mary Pope Osborne - Magic Tree House - Snow Leopards and Other Wild Cats (epub)"),
])
def test_parent_series_prefix_with_exact_title(work, series, rel):
    assert m(work, [MPO], rel, series) == ("exact", ())


def test_prefix_match_still_needs_the_author():
    assert m("Snow Leopards and Other Wild Cats", [MPO], "Magic Tree House - Snow Leopards and Other Wild Cats (epub)", [{"name": FT, "position": 30}]) is None


@pytest.mark.parametrize("work,rel", [
    ("Dinosaurs", "Mary Pope Osborne - Magic Tree House - Dinosaurs Before Dark"),
    ("Ghosts", "Mary Pope Osborne - Magic Tree House - A Good Night for Ghosts"),
    ("Texas", "Hurricane Heroes in Texas by Mary Pope Osborne [ENG / EPUB]"),
    ("Dinosaurs", "Magic Tree House 1 - Dinosaurs Before Dark by Mary Pope Osborne [EPUB]"),
])
def test_prefix_without_the_exact_title_stays_rejected(work, rel):
    assert m(work, [MPO], rel, [{"name": FT, "position": 1}]) is None


@pytest.mark.parametrize("work,rel", [
    ("Rain Forests", "Rain Forests by Mary Pope Osborne, Will Osborne [ENG / EPUB]"),
    ("Polar Bears and the Arctic", "Polar Bears and the Arctic by Mary Pope Osborne, Natalie Pope Boyce [ENG / EPUB]"),
])
def test_co_author_and_unknown_placeholder(work, rel):
    assert m(work, [MPO, "Unknown"], rel) == ("exact", ())


def test_extra_person_needs_the_primary_author_and_an_exact_title():
    assert m("Rain Forests", [MPO, "Unknown"], "Rain Forests by Will Osborne, Jane Doe [ENG / EPUB]") is None
    assert m("Rain Forests", [MPO, "Unknown"], "Rain Forests and Rivers by Mary Pope Osborne, Will Osborne [EPUB]") is None


def test_aka_titles_try_each_side():
    rel = "Danger in the Darkest Hour aka World at War, 1944 by Mary Pope Osborne [ENG / EPUB] [VIP]"
    assert m("Danger in the Darkest Hour", [MPO], rel) == ("exact", ())
    assert m("World at War, 1944", [MPO], rel) == ("exact", ())
    assert m("Something Else", [MPO], rel) is None


def test_graphic_novel_work_does_not_take_the_novel():
    work = "Midnight on the Moon (Graphic Novel)"
    assert m(work, [MPO], "Midnight on the Moon by Mary Pope Osborne [ENG / EPUB]") is None
    assert m(work, [MPO], "Midnight on the Moon Graphic Novel by Mary Pope Osborne [ENG / EPUB]") == ("exact", ())
    assert m("Midnight on the Moon", [MPO], "Midnight on the Moon by Mary Pope Osborne [ENG / EPUB]") == ("exact", ())


def test_pair_is_recognised_when_the_catalogue_titles_carry_notes():
    ids = [migration._find_or_create_stub({"title": t, "author": MPO, "identifiers": {}})
           for t in ("Hurry up, Houdini (Magic Tree House #50)", "High Time for Heroes (Magic Tree House #51)")]
    sid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, MTH, t, t))
        for i, wid in enumerate(ids):
            c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, str(50 + i)))
    title = "Hurry Up, Houdini! / High Time for Heroes by Mary Pope Osborne [ENG / MP3]"
    for wid in ids:
        assert pairs.pair_works(title, wid, "audiobook")


def test_strip_trailing_notes():
    s = lambda t: releases.strip_trailing_notes(t)[0]  # noqa: E731
    assert s("Polar Bears and the Arctic (Magic Tree House Research Guide)") == "Polar Bears and the Arctic"
    assert s("A Big Day for Baseball (Magic Tree House (R))") == "A Big Day for Baseball"
    assert s("Baseball : A Nonfiction Companion to Magic Tree House #29") == "Baseball"
    assert s("China : Land of the Emperor's Great Wall : A Nonfiction Companion to Magic Tree House #14") == "China : Land of the Emperor's Great Wall"
    assert s("Space (Magic Tree House Rsrch Gdes(R))") == "Space"
    assert s("Dune") == "Dune"


def _work(title, series=None):
    wid = migration._find_or_create_stub({"title": title, "author": MPO, "identifiers": {}})
    return wid


@pytest.mark.parametrize("title,clean", [
    ("Polar Bears and the Arctic (Magic Tree House Research Guide)", "Polar Bears and the Arctic"),
    ("Hurry up, Houdini (Magic Tree House #50)", "Hurry up, Houdini"),
    ("Baseball : A Nonfiction Companion to Magic Tree House #29", "Baseball"),
    ("Warriors in Winter (Magic Tree House (R))", "Warriors in Winter"),
])
def test_query_plan_sends_the_clean_title_and_the_stored_one(title, clean):
    qs = [p["q"] for p in releases.query_plan(_work(title), "ebook")]
    clean, title = releases.query_text(clean), releases.query_text(title)   # #833: no punctuation in a query
    assert f"{MPO} {clean}" in qs and clean in qs
    assert qs.index(f"{MPO} {clean}") < qs.index(f"{MPO} {title}")
    assert title in qs


def test_query_plan_graphic_novel_hint_is_a_plain_word():
    qs = [p["q"] for p in releases.query_plan(_work("Night of the Ninjas (Graphic Novel)"), "ebook")]
    assert f"{MPO} Night of the Ninjas Graphic Novel" in qs
    assert all("(" not in q for q in qs[:2])
    plain = [p["q"] for p in releases.query_plan(_work("Dune"), "ebook")]
    assert plain == [f"{MPO} Dune", "Dune"]


def test_query_plan_does_not_double_graphic_novel():
    wid = _work("Christmas in Camelot Graphic Novel")
    sid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, "Magic Tree House Merlin Mission Graphic Novels", t, t))
        c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, "1"))
    qs = [p["q"] for p in releases.query_plan(wid, "ebook")]
    assert not any("Graphic Novel Graphic Novel" in q for q in qs)
    assert qs.count(f"{MPO} Christmas in Camelot Graphic Novel") == 1


def test_graphic_novel_titled_work_matches_only_the_graphic_novel_release():
    work = "Christmas in Camelot Graphic Novel"
    assert m(work, [MPO], "Christmas in Camelot: The Graphic Novel by Mary Pope Osborne [ENG / EPUB]") == ("exact", ())
    assert m(work, [MPO], "Christmas in Camelot by Mary Pope Osborne [ENG / EPUB]") is None
