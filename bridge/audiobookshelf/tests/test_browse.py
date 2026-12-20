"""Browsing beyond the library list (#215): authors, series in reading order, collections and search, with the
REAL aioaudiobookshelf client where it has a call for it. Fixtures: `w-multi` is the multipart book (three
files), `w-single` the standalone single-file m4b; both are in "The Series". `w-nodur` sits in an uncertain
series ("Maybe A Saga") that bookdoe hides unless the user's Show-uncertain setting is on."""

from __future__ import annotations

import aiohttp
from aioaudiobookshelf.schema.library import LibraryItemExpandedBook, LibraryItemMinifiedBook

from .test_contract import collect, login

MULTI, SINGLE, NODUR = "w-multi_a-multi", "w-single_a-single", "w-nodur_a-nodur"


async def get(client, path: str, status: int = 200):
    async with client.session_config.session.get(client.session_config.url + path,
                                                 headers={"Authorization": f"Bearer {client.session_config.token}"}) as r:
        assert r.status == status, (path, r.status, await r.text())
        return await r.json()


async def logged_in(bridge, user: str = "alice"):
    client, _cfg, http = await login(bridge.url, user)
    return client, http


def set_positions(fake, single: str | None, multi: str | None) -> None:
    for w in fake.cat["works"]:
        pos = {"w-single": single, "w-multi": multi}.get(w["id"])
        if pos is not None:
            w["series"] = [{"id": "se-one", "name": "The Series", "position": pos}]


# ---------------------------------------------------------------- authors
async def test_author_list_and_detail_cover_the_multipart_and_standalone_books(bridge, fake):
    set_positions(fake, single="2", multi="1")
    alice, http = await logged_in(bridge)
    try:
        authors = {a.name: a for a in await alice.get_library_authors(library_id="lib-books")}
        assert set(authors) == {"Ann Author", "Bob Writer"}
        raw = (await get(alice, "/api/libraries/lib-books/authors"))["authors"]
        assert {a["name"]: a["numBooks"] for a in raw}["Ann Author"] == 3  # single, multi, hidden
        ann = await alice.get_author(author_id="au-ann", include_items=True, include_series=True)
        assert {i.id_ for i in ann.library_items} == {SINGLE, MULTI, "w-hidden_a-hidden"}
        assert [(s.name, [i.id_ for i in s.items]) for s in ann.series] == [("The Series", [MULTI, SINGLE])]
        assert (await alice.get_author(author_id="au-ann")).name == "Ann Author"
        await get(alice, "/api/authors/au-nobody", 404)
    finally:
        await http.close()


# ---------------------------------------------------------------- series
async def test_series_list_and_detail_follow_the_series_positions(bridge, fake):
    set_positions(fake, single="2", multi="1")  # reading order differs from catalogue order
    alice, http = await logged_in(bridge)
    try:
        series = await collect(alice.get_library_series(library_id="lib-books"))
        assert [(s.name, [b.id_ for b in s.books]) for s in series] == [("The Series", [MULTI, SINGLE])]
        raw = (await get(alice, "/api/libraries/lib-books/series?limit=10"))["results"][0]
        assert [(b["id"], b["media"]["metadata"]["series"]["sequence"]) for b in raw["books"]] == [(MULTI, "1"), (SINGLE, "2")]
        detail = await alice.get_series(series_id="se-one", include_progress=True)
        assert detail.name == "The Series" and detail.progress.library_item_ids == [MULTI, SINGLE]
        books = (await get(alice, "/api/series/se-one"))["books"]
        assert [LibraryItemMinifiedBook.from_dict(b).id_ for b in books] == [MULTI, SINGLE]
        expanded = await alice.get_library_item_book(book_id=MULTI, expanded=True)
        assert [(s.name, s.sequence) for s in expanded.media.metadata.series] == [("The Series", "1")]
        await get(alice, "/api/series/se-nothing", 404)
        assert (await get(alice, "/api/libraries/lib-podcasts/series"))["results"] == []
    finally:
        await http.close()


async def test_a_book_without_a_position_sorts_after_the_numbered_ones(bridge, fake):
    set_positions(fake, single="", multi="1.5")
    alice, http = await logged_in(bridge)
    try:
        detail = await alice.get_series(series_id="se-one", include_progress=True)
        assert detail.progress.library_item_ids == [MULTI, SINGLE]
    finally:
        await http.close()


async def test_uncertain_series_are_hidden_by_default(bridge, fake):
    alice, http = await logged_in(bridge)
    try:
        assert [s.name for s in await collect(alice.get_library_series(library_id="lib-books"))] == ["The Series"]
        await get(alice, "/api/series/se-maybe", 404)
        nodur = await get(alice, f"/api/items/{NODUR}?expanded=1")
        assert nodur["media"]["metadata"]["series"] == [] and nodur["media"]["metadata"]["seriesName"] == ""
        bob = await alice.get_author(author_id="au-bob", include_items=True, include_series=True)
        assert NODUR in {i.id_ for i in bob.library_items} and bob.series == []
        found = await get(alice, "/api/libraries/lib-books/search?q=saga")
        assert found["book"] == [] and found["series"] == []
        assert any("include_uncertain=false" in r["qs"] for r in fake.requests if r["path"].endswith("/series"))
    finally:
        await http.close()


async def test_uncertain_series_are_shown_when_the_users_setting_is_on(start_bridge, fake):
    bridge = await start_bridge(BRIDGE_USER_ALICE_SHOW_UNCERTAIN_SERIES="1")
    alice, http = await logged_in(bridge)
    bob, http_bob = await logged_in(bridge, "bob")
    try:
        names = [s.name for s in await collect(alice.get_library_series(library_id="lib-books"))]
        assert names == ["Maybe A Saga", "The Series"]
        assert (await alice.get_series(series_id="se-maybe", include_progress=True)).progress.library_item_ids == [NODUR]
        nodur = await get(alice, f"/api/items/{NODUR}?expanded=1")
        assert nodur["media"]["metadata"]["seriesName"] == "Maybe A Saga"
        found = await get(alice, "/api/libraries/lib-books/search?q=saga")
        assert [(b["libraryItem"]["id"], b["matchKey"]) for b in found["book"]] == [(NODUR, "series")]
        assert [s["series"]["name"] for s in found["series"]] == ["Maybe A Saga"]
        # the setting is per user: bob's is off
        assert [s.name for s in await collect(bob.get_library_series(library_id="lib-books"))] == ["The Series"]
    finally:
        await http.close()
        await http_bob.close()


# ---------------------------------------------------------------- collections
async def test_favorites_are_a_collection_of_the_users_audiobooks(bridge):
    alice, http = await logged_in(bridge)
    bob, http_bob = await logged_in(bridge, "bob")
    try:
        cols = await collect(alice.get_library_collections(library_id="lib-books"))
        assert [(c.id_, c.name) for c in cols] == [("col-favorites", "Favorites")]
        col = await alice.get_collection(collection_id="col-favorites")
        # favourites order, newest first; the ebook-only favourite is not an audiobook and is left out
        assert [b.id_ for b in col.books] == [MULTI, SINGLE]
        assert [len(b.media.tracks) for b in col.books] == [3, 1]
        assert await collect(alice.get_library_collections(library_id="lib-podcasts")) == []
        assert await collect(bob.get_library_collections(library_id="lib-books")) == []  # bob has no favourites
        await get(alice, "/api/collections/col-other", 404)
    finally:
        await http.close()
        await http_bob.close()


# ---------------------------------------------------------------- search
async def search(client, q: str, lib: str = "lib-books", **extra) -> dict:
    qs = "&".join(f"{k}={v}" for k, v in {"q": q, **extra}.items())
    return await get(client, f"/api/libraries/{lib}/search?{qs}")


def hits(found: dict) -> list[tuple[str, str, str]]:
    return [(b["libraryItem"]["id"], b["matchKey"], b["matchText"]) for b in found["book"]]


async def test_search_matches_title_author_narrator_and_series(bridge):
    alice, http = await logged_in(bridge)
    try:
        assert hits(await search(alice, "three")) == [(MULTI, "title", "Three Parts")]
        by_author = await search(alice, "ANN")  # case-insensitive
        assert {h[0] for h in hits(by_author)} == {SINGLE, MULTI, "w-hidden_a-hidden"}
        assert {h[1] for h in hits(by_author)} == {"authors"}
        assert [(a["id"], a["numBooks"]) for a in by_author["authors"]] == [("au-ann", 3)]
        by_narrator = await search(alice, "nia")
        assert hits(by_narrator) == [(SINGLE, "narrators", "Nia Narrator")]
        assert by_narrator["narrators"] == [{"name": "Nia Narrator", "numBooks": 1}]
        by_series = await search(alice, "the series")
        assert hits(by_series) == [(SINGLE, "series", "The Series"), (MULTI, "series", "The Series")]
        assert [(s["series"]["id"], [b["id"] for b in s["books"]]) for s in by_series["series"]] == [("se-one", [SINGLE, MULTI])]
        for b in by_series["book"]:  # the full item, as ABS sends it, parses with the real client
            assert LibraryItemExpandedBook.from_dict(b["libraryItem"]).media.metadata.title
        nothing = await search(alice, "zzz")
        assert nothing == {"book": [], "authors": [], "narrators": [], "series": [], "tags": [], "genres": []}
    finally:
        await http.close()


async def test_search_limit_scope_and_errors(bridge):
    alice, http = await logged_in(bridge)
    bob, http_bob = await logged_in(bridge, "bob")
    try:
        assert len((await search(alice, "ann", limit=1))["book"]) == 1
        assert "w-hidden_a-hidden" not in {h[0] for h in hits(await search(bob, "ann"))}  # only bob's shelf
        pods = await search(alice, "show", lib="lib-podcasts")
        assert [(p["libraryItem"]["id"], p["matchKey"]) for p in pods["podcast"]] == [("pod_sh-1", "title")]
        await get(alice, "/api/libraries/lib-books/search?q=", 400)
        await get(alice, "/api/libraries/lib-none/search?q=x", 404)
        async with aiohttp.ClientSession() as anon, anon.get(bridge.url + "/api/libraries/lib-books/search?q=ann") as r:
            assert r.status == 401  # no token, no catalogue
    finally:
        await http.close()
        await http_bob.close()
