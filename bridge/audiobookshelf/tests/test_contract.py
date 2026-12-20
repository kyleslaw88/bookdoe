"""The REAL aioaudiobookshelf client (whatever version is installed: the one Music Assistant 2.10.13
pins, and the one its newest beta pins) against the bridge, which sits on a fake bookdoe."""

from __future__ import annotations

import json

import aiohttp
import pytest
from aioaudiobookshelf import (
    SessionConfiguration,
    get_user_and_socket_client,
    get_user_client,
    get_user_client_by_token,
)
from aioaudiobookshelf.exceptions import LoginError
from aioaudiobookshelf.schema.calls_items import PlaybackSessionParameters
from aioaudiobookshelf.schema.calls_session import CloseOpenSessionsParameters, SyncOpenSessionParameters
from aioaudiobookshelf.schema.session import DeviceInfo

from .conftest import API_KEY_ALICE, PASSWORDS

DEVICE = DeviceInfo(device_id="ma_inst_item", client_name="Music Assistant test", client_version="2.10.13",
                    manufacturer="", model="srv")
PARAMS = PlaybackSessionParameters(device_info=DEVICE, force_direct_play=True, force_transcode=False,
                                   supported_mime_types=[], media_player="Music Assistant test")


async def login(url: str, user: str = "alice", pw: str | None = None, per_page: int = 2):
    http = aiohttp.ClientSession()
    cfg = SessionConfiguration(session=http, url=url, pagination_items_per_page=per_page, logger=None)
    client = await get_user_client(session_config=cfg, username=user, password=pw or PASSWORDS[user])
    return client, cfg, http


async def collect(gen) -> list:
    """Like MA: read pages until one is empty (0.1.25 never ends by itself; 0.2.x also stops at the total)."""
    out = []
    async for page in gen:
        if not page.results:
            break
        out += page.results
    return out


@pytest.fixture
async def alice(bridge):
    client, cfg, http = await login(bridge.url)
    yield client
    await http.close()


# ---------------------------------------------------------------- login
async def test_login_good_returns_a_token_and_a_user(alice):
    assert alice.user.username == "alice"
    assert alice.session_config.token and alice.session_config.token.startswith("brl_")


async def test_login_bad_password_is_rejected_with_login_error(bridge):
    async with aiohttp.ClientSession() as http:
        cfg = SessionConfiguration(session=http, url=bridge.url)
        with pytest.raises(LoginError):
            await get_user_client(session_config=cfg, username="alice", password="wrong")
        with pytest.raises(LoginError):
            await get_user_client(session_config=cfg, username="nobody", password=PASSWORDS["alice"])
        with pytest.raises(LoginError):  # another user's password does not log in as this user
            await get_user_client(session_config=cfg, username="alice", password=PASSWORDS["bob"])


async def test_api_key_login_good_and_bad(bridge):
    async with aiohttp.ClientSession() as http:
        good = SessionConfiguration(session=http, url=bridge.url, token=API_KEY_ALICE)
        client = await get_user_client_by_token(session_config=good)
        assert client.user.username == "alice"
        assert [lib.name for lib in await client.get_all_libraries()]
        bad = SessionConfiguration(session=http, url=bridge.url, token="not-a-valid-api-key-123")
        with pytest.raises(LoginError):
            await get_user_client_by_token(session_config=bad)


async def test_requests_without_a_valid_token_are_refused(bridge):
    async with aiohttp.ClientSession() as http:
        for tok in (None, "brl_nope"):
            async with http.get(bridge.url + "/api/libraries", headers={"Authorization": f"Bearer {tok}"} if tok else {}) as r:
                assert r.status == 401
                assert (await r.json())["error"]


async def test_logout_is_accepted(alice):
    async with alice.session_config.session.post(alice.session_config.url + "/logout", headers={"x-refresh-token": "x"}) as r:
        assert r.status == 200


# ---------------------------------------------------------------- full library sync (what MA does)
async def test_full_sync_parses_with_the_real_client(alice):
    libs = await alice.get_all_libraries()
    assert {lib.media_type.value for lib in libs} == {"book", "podcast"}
    book_lib = next(lib for lib in libs if lib.media_type.value == "book")
    pod_lib = next(lib for lib in libs if lib.media_type.value == "podcast")

    assert (await alice.get_my_user()).username == "alice"

    minified = await collect(alice.get_library_items(library_id=book_lib.id_))
    ids = {m.id_ for m in minified}
    # four audiobooks (the ebook-only work is not a book here); paging with 2 per page reached all of them
    assert ids == {"w-single_a-single", "w-multi_a-multi", "w-nodur_a-nodur", "w-done_a-done", "w-hidden_a-hidden"}

    expanded = await alice.get_library_item_batch_book(item_ids=sorted(ids))
    assert {e.id_ for e in expanded} == ids
    by_id = {e.id_: e for e in expanded}
    single = by_id["w-single_a-single"]
    assert single.media.metadata.title == "Single File"
    assert [a.name for a in single.media.metadata.authors] == ["Ann Author"]
    assert single.media.metadata.narrators == ["Nia Narrator"]
    assert len(single.media.chapters) == 2 and single.media.duration == 90.0
    multi = by_id["w-multi_a-multi"]
    assert [round(t.start_offset) for t in multi.media.tracks] == [0, 30, 60]

    authors = await alice.get_library_authors(library_id=book_lib.id_)
    assert {a.name for a in authors} == {"Ann Author", "Bob Writer"}
    assert [n.name for n in await alice.get_library_narrators(library_id=book_lib.id_)] == ["Nia Narrator"]
    series = await collect(alice.get_library_series(library_id=book_lib.id_))
    assert [s.name for s in series] == ["The Series"] and [b.id_ for b in series[0].books] == ["w-single_a-single", "w-multi_a-multi"]
    cols = await collect(alice.get_library_collections(library_id=book_lib.id_))
    assert [(c.name, [b.id_ for b in c.books]) for c in cols] == [("Favorites", ["w-multi_a-multi", "w-single_a-single"])]
    assert await collect(alice.get_library_playlists(library_id=book_lib.id_)) == []

    # narrator filter, as MA browses "narrator -> books"
    from aioaudiobookshelf.helpers import FilterGroup, get_library_filter_string  # noqa: PLC0415
    flt = get_library_filter_string(filter_group=FilterGroup.NARRATORS, filter_value="na-nia")
    assert [m.id_ for m in await collect(alice.get_library_items(library_id=book_lib.id_, filter_str=flt))] == ["w-single_a-single"]

    pods = await collect(alice.get_library_items(library_id=pod_lib.id_))
    assert [p.id_ for p in pods] == ["pod_sh-1"]
    pod = await alice.get_library_item_podcast(podcast_id="pod_sh-1", expanded=True)
    assert [e.title for e in pod.media.episodes] == ["Episode One", "Episode Two"]  # the missing one is skipped
    assert [e.id_ for e in (await alice.get_library_item_batch_podcast(item_ids=["pod_sh-1"]))[0].media.episodes][0] == "ep-1"


async def test_author_and_series_pages_return_valid_data(alice):
    author = await alice.get_author(author_id="au-ann", include_items=True, include_series=True)
    assert author.name == "Ann Author"
    assert {i.id_ for i in author.library_items} == {"w-single_a-single", "w-multi_a-multi", "w-hidden_a-hidden"}
    assert [s.name for s in author.series] == ["The Series"]
    assert (await alice.get_author(author_id="au-ann")).name == "Ann Author"
    series = await alice.get_series(series_id="se-one", include_progress=True)
    assert series.name == "The Series" and series.progress.library_item_ids == ["w-single_a-single", "w-multi_a-multi"]
    assert not series.progress.is_finished


async def test_home_shelves_parse(alice, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 5.0, 0.4)
    shelves = await alice.get_library_personalized_view(library_id="lib-books", limit=5)
    ids = [s.id_ for s in shelves]
    assert "continue-listening" in ids and "recently-added" in ids
    cont = next(s for s in shelves if s.id_ == "continue-listening")
    assert [e.id_ for e in cont.entities] == ["w-multi_a-multi"]
    assert await alice.get_library_personalized_view(library_id="lib-podcasts") == []


# ---------------------------------------------------------------- progress
async def test_progress_comes_from_bookdoe_and_maps_onto_the_whole_book(alice, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 5.0, 0.4)   # part 2 + 5 s -> 35 s into the book
    p = await alice.get_my_media_progress(item_id="w-multi_a-multi")
    assert p.current_time == 35.0 and p.duration == 90.0 and not p.is_finished
    assert await alice.get_my_media_progress(item_id="w-single_a-single") is None   # 404 means "no progress"
    fake.episodes["alice"]["ep-1"] = {"position": 20, "played": False}
    ep = await alice.get_my_media_progress(item_id="pod_sh-1", episode_id="ep-1")
    assert ep.current_time == 20.0
    user = await alice.get_my_user()
    got = {(m.library_item_id, m.episode_id): m for m in user.media_progress}
    assert ("w-multi_a-multi", None) in got and ("pod_sh-1", "ep-1") in got
    done = got[("w-done_a-done", None)]  # finished in bookdoe (read_status) without a position row
    assert done.is_finished


async def test_progress_updates_go_back_to_bookdoe_for_this_user(alice, fake):
    await alice.update_my_media_progress(item_id="w-multi_a-multi", duration_seconds=90.0, progress_seconds=65.0, is_finished=False)
    row = fake.progress["alice"]["a-multi"]
    assert (row["file_id"], row["position"]) == ("f-p3", 5.0)       # 65 s = part 3 + 5 s
    assert fake.progress["bob"] == {}
    await alice.update_my_media_progress(item_id="pod_sh-1", episode_id="ep-2", duration_seconds=60.0, progress_seconds=30.0, is_finished=False)
    assert fake.episodes["alice"]["ep-2"]["position"] == 30.0
    await alice.update_my_media_progress(item_id="pod_sh-1", episode_id="ep-2", duration_seconds=60.0, progress_seconds=0.0, is_finished=True)
    assert fake.episodes["alice"]["ep-2"]["played"] is True


async def test_finished_book_is_saved_as_100_percent_and_unplayed_removes_it(alice, fake):
    await alice.update_my_media_progress(item_id="w-single_a-single", duration_seconds=90.0, progress_seconds=0.0, is_finished=True)
    row = fake.progress["alice"]["a-single"]
    assert row["percent"] == 1.0 and row["position"] == 90.0
    p = await alice.get_my_media_progress(item_id="w-single_a-single")
    assert p.is_finished
    await alice.remove_my_media_progress(media_progress_id="w-single_a-single")
    assert "a-single" not in fake.progress["alice"]
    await alice.update_my_media_progress(item_id="pod_sh-1", episode_id="ep-1", duration_seconds=60.0, progress_seconds=0.0, is_finished=True)
    await alice.remove_my_media_progress(media_progress_id="ep_ep-1")
    assert fake.episodes["alice"]["ep-1"] == {"position": 0, "played": False}


# ---------------------------------------------------------------- playback sessions
async def fetch(client, content_url: str, rng: str | None = None) -> tuple[int, bytes]:
    """What MA's ffmpeg does: GET {url}{contentUrl}?token=<token> with Range."""
    cfg = client.session_config
    headers = {"Range": rng} if rng else {}
    async with cfg.session.get(f"{cfg.url}{content_url}", params={"token": cfg.token}, headers=headers) as r:
        return r.status, await r.read()


async def test_single_file_session_plays_syncs_and_closes(alice, fake):
    fake.seed_progress("alice", "w-single", "a-single", "f-single", 50.0, 0.55)
    s = await alice.get_playback_session(session_parameters=PARAMS, item_id="w-single_a-single")
    assert s.start_time == 50.0 and s.duration == 90.0 and len(s.audio_tracks) == 1
    status, body = await fetch(alice, s.audio_tracks[0].content_url, "bytes=0-99")
    assert status == 206 and len(body) == 100
    await alice.sync_open_session(session_id=s.id_, parameters=SyncOpenSessionParameters(current_time=60.0, time_listened=10.0, duration=90.0))
    assert fake.progress["alice"]["a-single"]["position"] == 60.0
    assert (await alice.get_open_session(session_id=s.id_)).id_ == s.id_
    await alice.close_open_session(session_id=s.id_, parameters=CloseOpenSessionsParameters(current_time=30.0, time_listened=5.0, duration=90.0))
    assert fake.progress["alice"]["a-single"]["position"] == 30.0
    from aioaudiobookshelf.exceptions import SessionNotFoundError  # noqa: PLC0415
    with pytest.raises(SessionNotFoundError):
        await alice.get_open_session(session_id=s.id_)


async def test_multi_file_session_resumes_in_the_right_part_and_seeks_across_parts(alice, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 4.0, 0.38)
    s = await alice.get_playback_session(session_parameters=PARAMS, item_id="w-multi_a-multi")
    assert s.start_time == 34.0
    assert [(round(t.start_offset), round(t.duration)) for t in s.audio_tracks] == [(0, 30), (30, 30), (60, 30)]
    for t in s.audio_tracks:  # every part streams, all at once like MA's ffmpeg does
        assert (await fetch(alice, t.content_url, "bytes=0-"))[0] in (200, 206)
    await alice.sync_open_session(session_id=s.id_, parameters=SyncOpenSessionParameters(current_time=65.0, time_listened=1.0, duration=90.0))
    assert (fake.progress["alice"]["a-multi"]["file_id"], fake.progress["alice"]["a-multi"]["position"]) == ("f-p3", 5.0)


async def test_playing_to_the_end_saves_100_percent(alice, fake):
    s = await alice.get_playback_session(session_parameters=PARAMS, item_id="w-single_a-single")
    await alice.close_open_session(session_id=s.id_, parameters=CloseOpenSessionsParameters(current_time=90.0, time_listened=90.0, duration=90.0))
    assert fake.progress["alice"]["a-single"]["percent"] == 1.0


async def test_podcast_episode_session(alice, fake):
    fake.episodes["alice"]["ep-1"] = {"position": 20, "played": False}
    s = await alice.get_playback_session(session_parameters=PARAMS, item_id="pod_sh-1", episode_id="ep-1")
    assert s.start_time == 20.0 and str(getattr(s.media_type, "value", s.media_type)) == "podcast"
    assert (await fetch(alice, s.audio_tracks[0].content_url))[0] == 200
    await alice.sync_open_session(session_id=s.id_, parameters=SyncOpenSessionParameters(current_time=42.0, time_listened=1.0, duration=60.0))
    assert fake.episodes["alice"]["ep-1"]["position"] == 42.0
    await alice.close_open_session(session_id=s.id_)


async def test_session_for_an_unknown_item_is_a_clean_error_not_a_crash(alice):
    from aioaudiobookshelf.exceptions import ApiError, NotFoundError  # noqa: PLC0415
    with pytest.raises((ApiError, NotFoundError)):
        await alice.get_playback_session(session_parameters=PARAMS, item_id="w-nope_a-nope")


# ---------------------------------------------------------------- socket.io handshake
async def test_socket_handshake_keeps_a_good_token_and_drops_a_bad_one(bridge):
    http = aiohttp.ClientSession()
    cfg = SessionConfiguration(session=http, url=bridge.url)
    client, sock = await get_user_and_socket_client(session_config=cfg, username="alice", password=PASSWORDS["alice"])
    try:
        await sock.init_client()
        import asyncio  # noqa: PLC0415
        for _ in range(50):
            if sock.client.connected:
                break
            await asyncio.sleep(0.05)
        assert sock.client.connected
        await asyncio.sleep(0.3)  # the auth event has been handled and the socket is still up
        assert sock.client.connected
    finally:
        await sock.shutdown()

    bad = SessionConfiguration(session=http, url=bridge.url, token="brl_wrong")
    from aioaudiobookshelf.client import SocketClient  # noqa: PLC0415
    sock2 = SocketClient(session_config=bad)
    try:
        await sock2.init_client()
        import asyncio  # noqa: PLC0415
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not sock2.client.connected:
                break
        assert not sock2.client.connected
    finally:
        await sock2.shutdown()
        await http.close()


# ---------------------------------------------------------------- restart with persisted tokens
async def test_tokens_and_sessions_survive_a_restart(start_bridge, fake):
    first = await start_bridge()
    client, cfg, http = await login(first.url)
    api_http = aiohttp.ClientSession()
    api_cfg = SessionConfiguration(session=api_http, url=first.url, token=API_KEY_ALICE)
    token_before = cfg.token
    s = await client.get_playback_session(session_parameters=PARAMS, item_id="w-multi_a-multi")
    _, stream_before = await fetch(client, s.audio_tracks[0].content_url, "bytes=0-9")

    await first.stop()
    second = await start_bridge()  # same data dir, same port, new process state
    assert second.url == first.url

    # the client keeps its stored token and carries on, with no new login
    assert (await client.get_my_user()).username == "alice"
    assert cfg.token == token_before
    # a fresh password login hands out the very same token
    c2, cfg2, http2 = await login(second.url)
    assert cfg2.token == token_before
    # the open session is still there and still streams from the same URL
    assert (await client.get_open_session(session_id=s.id_)).id_ == s.id_
    assert await fetch(client, s.audio_tracks[0].content_url, "bytes=0-9") == (206, stream_before)
    await client.sync_open_session(session_id=s.id_, parameters=SyncOpenSessionParameters(current_time=40.0, time_listened=1.0, duration=90.0))
    assert fake.progress["alice"]["a-multi"]["file_id"] == "f-p2"
    # the API key still works too
    assert (await (await get_user_client_by_token(session_config=api_cfg)).get_my_user()).username == "alice"
    for h in (http, http2, api_http):
        await h.close()


# ---------------------------------------------------------------- items in progress (#786)
async def in_progress(bridge, token_client) -> list:
    """GET /api/me/items-in-progress parsed with the real client's shelf schema (the client has no call for it)."""
    from aioaudiobookshelf.schema.shelf import ShelfLibraryItemMinified  # noqa: PLC0415
    data = json.loads(await token_client._get("/api/me/items-in-progress"))  # noqa: SLF001
    return [ShelfLibraryItemMinified.from_dict(d) for d in data["libraryItems"]]


async def test_items_in_progress_mixes_books_and_podcast_episodes_newest_first(alice, bridge, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 5.0, 0.4)        # updated_at 1700000100
    fake.episodes["alice"]["ep-2"] = {"position": 20.0, "played": False, "at": 1700000500.0}
    fake.seed_progress("alice", "w-single", "a-single", "f-single", 1.0, 0.1)
    fake.progress["alice"]["a-single"]["updated_at"] = 1700000900.0
    items = await in_progress(bridge, alice)
    assert [i.id_ for i in items] == ["w-single_a-single", "pod_sh-1", "w-multi_a-multi"]
    pod = items[1]
    assert pod.mediaType == "podcast"
    assert pod.recent_episode.id_ == "ep-2" and pod.recent_episode.library_item_id == "pod_sh-1"
    assert pod.progress_last_update_ms == 1700000500000


async def test_items_in_progress_without_an_episode_offers_the_next_one_of_the_last_show(alice, bridge, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 5.0, 0.4)
    assert [i.id_ for i in await in_progress(bridge, alice)] == ["w-multi_a-multi"]   # no show listened to yet
    await alice.update_my_media_progress(item_id="pod_sh-1", episode_id="ep-1", duration_seconds=60.0, progress_seconds=0.0,
                                         is_finished=True)           # finished on the bridge: not in progress any more
    items = await in_progress(bridge, alice)
    pod = next(i for i in items if i.id_ == "pod_sh-1")
    assert pod.recent_episode.id_ == "ep-2"                          # the newest unplayed episode, not the finished one
    assert pod.progress_last_update_ms > 1_700_000_000_000


async def test_all_progress_is_a_handful_of_reads_and_dates_episodes_for_real(alice, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 5.0, 0.4)
    fake.episodes["alice"]["ep-2"] = {"position": 20.0, "played": False, "at": 1700000500.0}
    fake.episodes["alice"]["ep-1"] = {"position": 0, "played": True}
    before = len(fake.requests)
    user = await alice.get_my_user()
    paths = [r["path"] for r in fake.requests[before:]]
    assert not [p for p in paths if p.startswith("/api/player/v1/progress/")], paths      # no read per book
    prog = {p.id_: p for p in user.media_progress}
    assert prog["ep_ep-2"].last_update == 1700000500000
    assert prog["ep_ep-1"].last_update == 0                                              # unknown: not "now"
    assert prog["w-multi_a-multi"].current_time == 35.0
