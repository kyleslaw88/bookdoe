"""bookdoe provider against the REAL Music Assistant 2.10.13 package (its MusicProvider, setup-flow
session, manifest parser and media models), a fake bookdoe server with the Player API's shapes and
no stubbed Music Assistant modules. Run by tests/test_music_assistant_contract.py in a Python 3.14
environment that has the 2.10.13 sources on its path; mass itself is a small stand-in (conftest.py)."""
from __future__ import annotations

import asyncio
import importlib
import logging
import sys
from types import SimpleNamespace

import pytest
from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderType, StreamType
from music_assistant_models.errors import LoginFailed, MediaNotFoundError, SetupFailedError
from music_assistant_models.media_items import Audiobook, Podcast, PodcastEpisode
from music_assistant_models.streamdetails import MultiPartPath

from conftest import PKG, TOKEN, make_mass

sys.path.insert(0, str(PKG.parent))
pkg = importlib.import_module("bookdoe")
provider_mod = importlib.import_module("bookdoe.provider")
setup_flow = importlib.import_module("bookdoe.setup_flow")


def config(**values):
    return ProviderConfig(type=ProviderType.MUSIC, domain="bookdoe", instance_id="bookdoe--test", values=values)


async def loaded(session, bookdoe, manifest, *, token=TOKEN, **options):
    mass = make_mass(session, url=bookdoe.url, token=token, options=options)
    prov = await pkg.setup(mass, manifest, config())
    await prov.handle_async_init()
    return prov, mass


async def collect(agen):
    return [x async for x in agen]


# ---- the contract gate ----
async def test_manifest_parses_in_the_real_parser_and_states_the_tested_range(manifest):
    assert manifest.domain == "bookdoe" and manifest.type.value == "music" and manifest.multi_instance
    assert manifest.requirements == []  # nothing for MA to pip-install at load
    assert "2.10.13" in manifest.description
    assert (PKG / "setup_flow.py").is_file()  # MA derives has_setup_flow from this file


async def test_setup_returns_a_music_provider_with_features_in_the_constructor(session, bookdoe, manifest):
    from music_assistant.models.music_provider import MusicProvider
    prov, _ = await loaded(session, bookdoe, manifest)
    assert isinstance(prov, MusicProvider) and prov.is_streaming_provider is False
    assert {f.name for f in prov.supported_features} == {"LIBRARY_AUDIOBOOKS", "LIBRARY_PODCASTS"}
    assert [e.key for e in await prov.get_config_entries()] == ["sync_progress"]
    await prov.unload()


@pytest.mark.parametrize("version", ["2.10.13", "2.10.14", "2.10.99"])
async def test_contract_accepts_the_tested_range(session, version):
    assert pkg.contract_problems(make_mass(session, version=version)) == []


@pytest.mark.parametrize("version", ["2.10.12", "2.9.0", "2.11.0", "3.0.0", "0.0.0", "", "dev"])
async def test_contract_refuses_other_versions(session, version):
    problems = pkg.contract_problems(make_mass(session, version=version))
    assert len(problems) == 1 and "tested range" in problems[0]


async def test_setup_fails_closed_with_one_clear_error_on_an_unknown_contract(session, manifest, caplog):
    mass = make_mass(session, version="2.11.0")
    with caplog.at_level(logging.DEBUG), pytest.raises(SetupFailedError):
        await pkg.setup(mass, manifest, config())
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "running without it" in errors[0].getMessage()


async def test_setup_fails_closed_when_the_stream_server_api_is_gone(session, manifest):
    mass = make_mass(session)
    mass.streams = SimpleNamespace(base_url=mass.streams.base_url)
    problems = pkg.contract_problems(mass)
    assert any("register_dynamic_route" in p for p in problems)
    with pytest.raises(SetupFailedError):
        await pkg.setup(mass, manifest, config())


async def test_a_renamed_provider_method_is_caught(session, monkeypatch):
    from music_assistant.models.music_provider import MusicProvider
    monkeypatch.delattr(MusicProvider, "get_resume_position")
    assert any("get_resume_position" in p for p in pkg.contract_problems(make_mass(session)))


# ---- setup flow, with the real SetupSession ----
async def run_flow(session, bookdoe, submissions):
    from music_assistant.models.setup_flow import SetupFlowContext, SetupSession
    finished = {}

    async def finish_handler(_session, values):
        finished.update(values)
        return {}

    mass = make_mass(session)
    mass.signal_event = lambda *a, **k: None
    ctx = SetupFlowContext(kind="setup", reason="user", domain="bookdoe")
    flow = SetupSession(mass, "flow1", ctx, finish_handler)
    task = asyncio.create_task(setup_flow.run_setup(flow))
    seen = []
    for values in submissions:
        while flow.current_step is None or (seen and flow.current_step is seen[-1][0]):
            await asyncio.sleep(0.01)
            if task.done():
                break
        if task.done():
            break
        seen.append((flow.current_step, dict(flow.current_step.errors or {})))
        flow.handle_submit(values)
    await asyncio.wait_for(task, 5)
    return finished, seen


async def test_setup_flow_rejects_a_wrong_token_and_stores_nothing_until_it_passes(session, bookdoe):
    finished, seen = await run_flow(session, bookdoe, [
        {"url": bookdoe.url, "token": "wrong"},
        {"url": bookdoe.url, "token": TOKEN},
    ])
    assert seen[0][1] == {} and seen[1][1] == {"base": "invalid_auth"}
    assert finished == {"url": bookdoe.url, "token": TOKEN}


async def test_setup_flow_reports_an_unreachable_or_malformed_url(session, bookdoe):
    finished, seen = await run_flow(session, bookdoe, [
        {"url": "books.example", "token": TOKEN},
        {"url": "http://127.0.0.1:1", "token": TOKEN},
        {"url": bookdoe.url, "token": TOKEN},
    ])
    assert [e for _, e in seen] == [{}, {"base": "cannot_connect"}, {"base": "cannot_connect"}]
    assert finished["url"] == bookdoe.url


async def test_provider_refuses_to_load_with_a_bad_token(session, bookdoe, manifest):
    with pytest.raises(LoginFailed):
        await loaded(session, bookdoe, manifest, token="wrong")


# ---- library ----
async def test_library_lists_books_and_podcasts_as_real_media_items(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    books = await collect(prov.get_library_audiobooks())
    assert all(isinstance(b, Audiobook) for b in books)
    by_name = {b.name: b for b in books}
    single = by_name["Single File Book"]
    assert (single.item_id, single.duration) == ("w-single|as-single", 90)
    assert list(single.authors) == ["Ann Author"] and list(single.narrators) == ["Ned Narrator"]
    shows = await collect(prov.get_library_podcasts())
    assert [p.name for p in shows] == ["Fake Show"] and isinstance(shows[0], Podcast)
    episodes = await collect(prov.get_podcast_episodes("s1"))
    assert [(e.item_id, e.position, e.duration) for e in episodes] == [("e1", 1, 60)]  # the missing one is skipped
    assert isinstance(episodes[0], PodcastEpisode)
    one = await prov.get_podcast_episode("e1")
    assert one.podcast.name == "Fake Show"
    with pytest.raises(MediaNotFoundError):
        await prov.get_podcast_episode("nope")
    with pytest.raises(MediaNotFoundError):
        await prov.get_audiobook("nope|nope")


async def test_audiobook_has_chapters_and_covers_are_fetched_with_the_token(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    book = await prov.get_audiobook("w-single|as-single")
    assert [(c.name, c.start) for c in book.metadata.chapters] == [("Opening", 0.0), ("Middle", 45.0)]
    image = next(iter(book.metadata.images))
    assert image.path == bookdoe.url + "/api/player/v1/library/w-single/cover"
    assert await prov.resolve_image(image.path) == b"\x89PNGcover"  # the server answers 401 without the token
    assert await prov.resolve_image("https://elsewhere.test/c.jpg") == "https://elsewhere.test/c.jpg"


# ---- resume and progress ----
async def test_resume_comes_from_bookdoe_and_is_zero_for_an_unplayed_book(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    with pytest.raises(NotImplementedError):  # nothing stored: MA falls back to its own history
        await prov.get_resume_position("w-multi|as-multi", MediaType.AUDIOBOOK)
    bookdoe.progress["as-multi"] = {"file_id": "f-p2", "position": 10.0, "updated_at": 1_700_000_000}
    played, ms, when = await prov.get_resume_position("w-multi|as-multi", MediaType.AUDIOBOOK)
    assert (played, ms) == (False, 40_000) and when.year == 2023
    assert (await prov.get_audiobook("w-multi|as-multi")).resume_position_ms == 40_000
    bookdoe.episode_progress["e1"] = 12.5
    assert await prov.get_resume_position("e1", MediaType.PODCAST_EPISODE) == (False, 12_500, None)


async def test_progress_is_written_back_for_books_and_episodes(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    await prov.on_played(MediaType.AUDIOBOOK, "w-multi|as-multi", False, 70, is_playing=False)
    saved = bookdoe.progress["as-multi"]
    assert (saved["file_id"], saved["position"], saved["asset_id"]) == ("f-p3", 10.0, "as-multi")
    await prov.on_played(MediaType.PODCAST_EPISODE, "e1", False, 33, is_playing=False)
    assert bookdoe.episode_progress["e1"] == 33.0
    await prov.on_played(MediaType.PODCAST_EPISODE, "e1", True, 60, is_playing=False)
    assert bookdoe.episode_progress["e1"] == 60.0


async def test_progress_sync_can_be_switched_off_and_a_failed_save_never_raises(session, bookdoe, manifest):
    prov, mass = await loaded(session, bookdoe, manifest)
    prov.config = config(sync_progress=ConfigEntry(key="sync_progress", type=ConfigEntryType.BOOLEAN, label="x", value=False))
    mass.config.get_raw_provider_config_value = lambda instance, key: False
    await prov.on_played(MediaType.AUDIOBOOK, "w-single|as-single", False, 5, is_playing=False)
    assert bookdoe.progress == {}
    prov.config = config()
    bookdoe.requests.clear()
    await prov.on_played(MediaType.AUDIOBOOK, "w-gone|as-gone", False, 5, is_playing=False)  # server answers 404


# ---- streaming ----
async def test_single_file_book_streams_over_http_with_the_token_header_and_can_seek(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    sd = await prov.get_stream_details("w-single|as-single", MediaType.AUDIOBOOK)
    assert sd.stream_type == StreamType.HTTP and sd.path == bookdoe.url + "/api/v1/library/w-single/files/f-single"
    assert (sd.duration, sd.can_seek, sd.allow_seek) == (90, True, True)
    assert sd.audio_format.content_type.value == "m4b"
    assert sd.extra_input_args == ["-headers", f"Authorization: Bearer {TOKEN}\r\n"]


async def test_episode_streams_with_the_token_and_an_absolute_url(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    sd = await prov.get_stream_details("e1", MediaType.PODCAST_EPISODE)
    assert sd.path == bookdoe.url + "/api/player/v1/podcasts/episodes/e1/audio" and sd.duration == 60 and sd.can_seek
    assert sd.extra_input_args[0] == "-headers"


async def test_multi_file_book_is_a_list_of_proxied_parts_with_durations(session, bookdoe, manifest):
    prov, mass = await loaded(session, bookdoe, manifest)
    sd = await prov.get_stream_details("w-multi|as-multi", MediaType.AUDIOBOOK)
    assert sd.stream_type == StreamType.HTTP and sd.duration == 90 and sd.can_seek
    assert all(isinstance(p, MultiPartPath) for p in sd.path) and [p.duration for p in sd.path] == [30.0] * 3
    assert sd.path[0].path.startswith("http://ma.test:8097/bookdoe--test_part?k=")
    assert TOKEN not in "".join(p.path for p in sd.path)  # the token never travels in the part URLs
    assert "/bookdoe--test_part" in mass.streams.routes


async def test_a_book_without_durations_plays_but_does_not_claim_to_seek(session, bookdoe, manifest):
    prov, _ = await loaded(session, bookdoe, manifest)
    sd = await prov.get_stream_details("w-nodur|as-nodur", MediaType.AUDIOBOOK)
    assert sd.can_seek is False and sd.allow_seek is False and len(sd.path) == 2


async def test_part_proxy_serves_the_bytes_with_the_token_and_forwards_range(session, bookdoe, manifest, aiohttp_client_like):
    prov, mass = await loaded(session, bookdoe, manifest)
    sd = await prov.get_stream_details("w-multi|as-multi", MediaType.AUDIOBOOK)
    url = sd.path[1].path
    body, status = await aiohttp_client_like(mass, url)
    assert (status, body) == (200, b"2" * 300)
    body, status = await aiohttp_client_like(mass, url, "bytes=100-")
    assert (status, body) == (206, b"2" * 200)
    assert ("GET", "/api/v1/library/w-multi/files/f-p2", "bytes=100-") in bookdoe.requests


@pytest.mark.parametrize("query", [
    "k=WRONG&u=/api/v1/library/w-multi/files/f-p1",
    "u=/api/v1/library/w-multi/files/f-p1",
])
async def test_part_proxy_refuses_a_wrong_or_missing_key(session, bookdoe, manifest, aiohttp_client_like, query):
    prov, mass = await loaded(session, bookdoe, manifest)
    body, status = await aiohttp_client_like(mass, f"{mass.streams.base_url}/bookdoe--test_part?{query}")
    assert status == 403 and bookdoe.requests[-1][1] == "/api/player/v1/me"  # nothing was fetched from bookdoe


@pytest.mark.parametrize("target", ["/api/player/v1/../../etc/passwd", "/admin/users", "//evil.test/x", "/api/v1/library/../admin"])
async def test_part_proxy_only_forwards_bookdoe_media_routes(session, bookdoe, manifest, aiohttp_client_like, target):
    prov, mass = await loaded(session, bookdoe, manifest)
    sd = await prov.get_stream_details("w-multi|as-multi", MediaType.AUDIOBOOK)
    key = sd.path[0].path.split("k=")[1].split("&")[0]
    body, status = await aiohttp_client_like(mass, f"{mass.streams.base_url}/bookdoe--test_part?k={key}&u={target}")
    assert status == 403


async def test_unload_removes_the_proxy_route(session, bookdoe, manifest):
    prov, mass = await loaded(session, bookdoe, manifest)
    await prov.unload()
    assert mass.streams.routes == {}
