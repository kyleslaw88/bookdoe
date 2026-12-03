"""The Music Assistant provider's bookdoe client (integrations/music_assistant/bookdoe/client.py)
against the real Player API: a device token lists and plays audiobooks and podcast episodes, the
resume position comes back, progress is written to bookdoe, and a kid's token sees only the kid's
shelf. The MA-facing provider is tested against the real Music Assistant package in
tests/test_music_assistant_contract.py."""
import asyncio
import importlib.util
import sys
from pathlib import Path

import httpx
import pytest

from app import db
from app.main import app
from test_player_api import local_mode, pair, world  # noqa: F401  (fixtures)
from test_podcast_playback import _episode

SRC = Path(__file__).resolve().parents[1] / "integrations" / "music_assistant" / "bookdoe" / "client.py"
spec = importlib.util.spec_from_file_location("bookdoe_ma_client", SRC)
ma = importlib.util.module_from_spec(spec)
sys.modules["bookdoe_ma_client"] = ma
spec.loader.exec_module(ma)

BASE = "http://books.test"


def client_for(token):
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)
    return ma.BookdoeClient(BASE, token, transport=ma.HttpxTransport(http), device_id="ma-test")


def run(coro):
    return asyncio.run(coro)


async def collect(agen):
    return [x async for x in agen]


def test_locate_and_elapsed_walk_the_tracks():
    t = [ma.Track("a", "u", 100), ma.Track("b", "u", 50)]
    assert ma.locate(t, 30)[1] == 30 and ma.locate(t, 120) == (t[1], 20) and ma.locate(t, 999)[0] is t[1]
    assert ma.elapsed_of(t, "b", 20) == 120 and ma.elapsed_of(t, "zzz", 5) == 0


def test_audiobook_plays_and_progress_round_trips_into_bookdoe(world):
    jane, jh = world["jane"]
    _, _, token = pair(jane, jh, name="Music Assistant", platform="music-assistant")
    w, a, fids = world["audio"]

    async def go():
        c = client_for(token)
        assert (await c.check())["account_type"] == "adult"
        books = await collect(c.audiobooks())
        work, asset = next((x, y) for x, y in books if x["title"] == "Spoken Book")
        assert asset["id"] == a
        plan = await c.plan(w, a)
        assert [t.id for t in plan.tracks] == fids and plan.duration == 1200 and plan.resume == 0
        # The stream URL works with the token and honours Range (what the speaker's ffmpeg does).
        body = b"".join([x async for x in c.stream(plan.tracks[1].url)])
        assert body.startswith(b"ID3")
        # 700 s into a two-track, 600 s-each book = 100 s into track two.
        assert await c.report_book(plan, 700, force=True) is True
        again = await c.plan(w, a)
        assert again.resume == 700
        # a second report inside the throttle window is skipped
        assert await c.report_book(plan, 710) is False
        await c.aclose()
    run(go())
    with db.session() as conn:
        row = conn.execute("SELECT file_id,position FROM media_progress WHERE asset_id=?", (a,)).fetchone()
    assert (row["file_id"], row["position"]) == (fids[1], 100)


def test_progress_appears_in_continue_listening(world):
    jane, jh = world["jane"]
    dev, _, token = pair(jane, jh)
    w, a, _ = world["audio"]

    async def go():
        c = client_for(token)
        await c.report_book(await c.plan(w, a), 50, force=True)
        await c.aclose()
    run(go())
    items = dev.get("/api/player/v1/continue").json()["items"]
    assert [i["work_id"] for i in items] == [w]


def test_kid_token_lists_only_the_kids_shelf_and_cannot_fetch_the_rest(world):
    owen, oh = world["owen"]
    _, _, token = pair(owen, oh, name="Owen MA")

    async def go():
        c = client_for(token)
        assert await collect(c.audiobooks()) == []
        with pytest.raises(ma.BookdoeHTTPError) as e:
            await c.audiobook(world["audio"][0])
        assert e.value.status == 404
        await c.aclose()
    run(go())


def test_bad_token_is_refused(world):
    async def go():
        c = client_for("alxd_nope")
        with pytest.raises(ma.BookdoeHTTPError) as e:
            await c.check()
        assert e.value.status in (401, 403)
        await c.aclose()
    run(go())


def test_podcast_episode_lists_resumes_and_saves_progress(world, tmp_path):
    jane, jh = world["jane"]
    _, _, token = pair(jane, jh)
    ep = _episode(tmp_path, root=False)

    async def go():
        c = client_for(token)
        shows = await c.podcasts()
        assert [s["title"] for s in shows] == ["The Show"]
        show = await c.show(shows[0]["id"])
        assert [e["id"] for s in show["seasons"] for e in s["episodes"]] == [ep]
        e = await c.episode(ep)
        assert e["url"].startswith(BASE) and e["position_seconds"] == 0
        assert (await c.report_episode(ep, 300, force=True)) is True
        assert (await c.episode(ep))["position_seconds"] == 300
        assert (await c.report_episode(ep, 310)) is False  # throttled
        body = b"".join([x async for x in c.stream(e["url"], 3)])
        assert body.startswith(bytes([0, 1, 2]))  # Range from byte 3, past "ID3"
        await c.aclose()
    run(go())
