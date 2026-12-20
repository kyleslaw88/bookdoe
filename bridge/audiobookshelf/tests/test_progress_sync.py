"""#214: playback progress and session sync between Audiobookshelf clients and bookdoe.

Start, resume and finish through play sessions; the `me` progress routes; offline queues (`/api/session/local`,
`/api/session/local-all`, `PATCH /api/me/progress/batch/update`) applied oldest first; and two clients on one book,
where the latest update wins and a finish is never cleared by an older update (bookdoe's conflict rule, which the
fake applies the same way)."""

from __future__ import annotations

import json
import time

import pytest

from bridge_abs.service import client_time

from .test_bridge import auth, token_for

BOOK = "w-single_a-single"   # one 90 s file


def now_ms(offset_s: float = 0.0) -> int:
    return int((time.time() + offset_s) * 1000)


async def play(http, url, tok, device="phone", item=BOOK) -> dict:
    async with http.post(f"{url}/api/items/{item}/play", json={"deviceInfo": {"deviceId": device}, "mediaPlayer": "test"},
                         headers=auth(tok)) as r:
        assert r.status == 200
        return await r.json()


async def post(http, url, tok, path, body, method="POST") -> tuple[int, object]:
    async with http.request(method, url + path, json=body, headers=auth(tok)) as r:
        text = await r.text()
        return r.status, json.loads(text) if text and r.content_type == "application/json" else text


async def progress(http, url, tok, item=BOOK) -> dict | None:
    async with http.get(f"{url}/api/me/progress/{item}", headers=auth(tok)) as r:
        return await r.json() if r.status == 200 else None


def positions_written(fake, asset="a-single") -> list[float]:
    return [json.loads(w["body"])["position"] for w in fake.writes("PUT") if w["path"].endswith(f"/progress/{asset}")]


# ---------------------------------------------------------------- start, resume, finish
async def test_start_sync_and_close_store_the_position_for_this_user_in_bookdoe(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    assert await progress(http, bridge.url, tok) is None
    s = await play(http, bridge.url, tok)
    assert s["currentTime"] == 0 and s["libraryItemId"] == BOOK and s["userId"] == "user-alice"
    assert (await post(http, bridge.url, tok, f"/api/session/{s['id']}/sync", {"currentTime": 20.0, "timeListened": 20}))[0] == 200
    assert (await post(http, bridge.url, tok, f"/api/session/{s['id']}/close", {"currentTime": 31.5}))[0] == 200
    row = fake.progress["alice"]["a-single"]
    assert row["position"] == 31.5 and row["file_id"] == "f-single" and fake.progress["bob"] == {}
    p = await progress(http, bridge.url, tok)
    assert p["currentTime"] == 31.5 and p["isFinished"] is False and p["duration"] == 90.0
    # the `me` progress list (GET /api/me/progress, Audiobookshelf's {mediaProgress}) and /api/me carry it too
    status, body = await post(http, bridge.url, tok, "/api/me/progress", None, "GET")
    listed = {m["libraryItemId"]: (m["currentTime"], m["isFinished"]) for m in body["mediaProgress"]}
    assert status == 200 and listed == {BOOK: (31.5, False), "w-done_a-done": (60.0, True)}   # w-done: finished in bookdoe
    status, body = await post(http, bridge.url, tok, "/api/me", None, "GET")
    assert {m["libraryItemId"]: m["currentTime"] for m in body["mediaProgress"]}[BOOK] == 31.5
    # bookdoe's Continue listening shelf (what the bookdoe web shows) has the book at that spot
    async with http.get(bridge.url + "/api/me/items-in-progress", headers=auth(tok)) as r:
        assert [i["id"] for i in (await r.json())["libraryItems"]] == [BOOK]


async def test_a_new_session_resumes_where_the_last_one_stopped_even_on_another_device(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    s = await play(http, bridge.url, tok, "phone")
    await post(http, bridge.url, tok, f"/api/session/{s['id']}/close", {"currentTime": 47.0})
    again = await play(http, bridge.url, tok, "car")
    assert again["currentTime"] == 47.0 and again["id"] != s["id"]
    # a position written in bookdoe itself (the web player) is where a compat client resumes too
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p2", 12.0)
    multi = await play(http, bridge.url, tok, "car", "w-multi_a-multi")
    assert multi["currentTime"] == 42.0                     # 30 s of part one + 12 s into part two


async def test_finishing_marks_the_book_finished_and_an_older_update_cannot_clear_it(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    s = await play(http, bridge.url, tok)
    await post(http, bridge.url, tok, f"/api/session/{s['id']}/sync", {"currentTime": 89.0})
    p = await progress(http, bridge.url, tok)
    assert p["isFinished"] is True and p["currentTime"] == 90.0 and fake.progress["alice"]["a-single"]["percent"] == 1.0
    # an update the phone made before the finish (queued offline) is refused: still finished
    status, _ = await post(http, bridge.url, tok, f"/api/me/progress/{BOOK}",
                           {"currentTime": 10.0, "isFinished": False, "lastUpdate": now_ms(-60)}, "PATCH")
    assert status == 200 and (await progress(http, bridge.url, tok))["isFinished"] is True
    # the latest update wins: listening again after the finish is applied
    await post(http, bridge.url, tok, f"/api/me/progress/{BOOK}", {"currentTime": 10.0, "isFinished": False,
                                                                    "lastUpdate": now_ms(1)}, "PATCH")
    p = await progress(http, bridge.url, tok)
    assert p["isFinished"] is False and p["currentTime"] == 10.0
    # and a client marking it finished by hand (PATCH isFinished) finishes it again
    await post(http, bridge.url, tok, f"/api/me/progress/{BOOK}", {"isFinished": True, "lastUpdate": now_ms(2)}, "PATCH")
    assert (await progress(http, bridge.url, tok))["isFinished"] is True


# ---------------------------------------------------------------- two clients on one book
async def test_two_clients_updating_the_same_book_the_latest_update_wins(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    phone, ma = await play(http, bridge.url, tok, "phone"), await play(http, bridge.url, tok, "music-assistant")
    assert phone["id"] != ma["id"]                                 # one open session per device, both open
    await post(http, bridge.url, tok, f"/api/session/{phone['id']}/sync", {"currentTime": 30.0})
    await post(http, bridge.url, tok, f"/api/session/{ma['id']}/sync", {"currentTime": 50.0})
    assert (await progress(http, bridge.url, tok))["currentTime"] == 50.0
    # the phone was offline at 35 s, before Music Assistant's update: its queued session reaches the server late
    status, body = await post(http, bridge.url, tok, "/api/session/local-all", {"sessions": [
        {"id": "play_local_1", "libraryItemId": BOOK, "currentTime": 35.0, "duration": 90.0, "updatedAt": now_ms(-30)}]})
    assert status == 200 and body["results"] == [{"id": "play_local_1", "success": True, "progressSynced": False}]
    assert (await progress(http, bridge.url, tok))["currentTime"] == 50.0
    # the phone moves on after that: its newer update wins, whichever client sent the last request before it
    await post(http, bridge.url, tok, f"/api/me/progress/{BOOK}", {"currentTime": 70.0, "lastUpdate": now_ms(1)}, "PATCH")
    assert (await progress(http, bridge.url, tok))["currentTime"] == 70.0
    # each user still has only their own position
    bob = await token_for(http, bridge.url, "bob")
    assert await progress(http, bridge.url, bob) is None


# ---------------------------------------------------------------- offline queues
async def test_offline_local_sessions_are_applied_oldest_first_and_answered_in_the_order_sent(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    sessions = [
        {"id": "play_local_c", "libraryItemId": BOOK, "currentTime": 60.0, "duration": 90.0, "updatedAt": now_ms(-10)},
        {"id": "play_local_a", "libraryItemId": BOOK, "currentTime": 20.0, "duration": 90.0, "updatedAt": now_ms(-30)},
        {"id": "play_local_x", "libraryItemId": "w-nope_a-nope", "currentTime": 5.0, "duration": 9.0, "updatedAt": now_ms(-25)},
        {"id": "play_local_b", "libraryItemId": BOOK, "currentTime": 40.0, "duration": 90.0, "updatedAt": now_ms(-20)},
    ]
    status, body = await post(http, bridge.url, tok, "/api/session/local-all", {"sessions": sessions})
    assert status == 200
    assert [(r["id"], r["success"]) for r in body["results"]] == [
        ("play_local_c", True), ("play_local_a", True), ("play_local_x", False), ("play_local_b", True)]
    assert body["results"][2]["error"] == "Media item not found"
    assert positions_written(fake) == [20.0, 40.0, 60.0]           # oldest first: each one newer than the last
    assert all(r["progressSynced"] for r in body["results"] if r["success"])
    assert (await progress(http, bridge.url, tok))["currentTime"] == 60.0
    # one session at a time (`/api/session/local`) is the same rule: an older one is accepted but changes nothing
    status, _ = await post(http, bridge.url, tok, "/api/session/local",
                           {"id": "play_local_d", "libraryItemId": BOOK, "currentTime": 15.0, "duration": 90.0, "updatedAt": now_ms(-40)})
    assert status == 200 and (await progress(http, bridge.url, tok))["currentTime"] == 60.0
    status, _ = await post(http, bridge.url, tok, "/api/session/local",
                           {"id": "play_local_e", "libraryItemId": BOOK, "currentTime": 89.5, "duration": 90.0, "updatedAt": now_ms()})
    assert status == 200 and (await progress(http, bridge.url, tok))["isFinished"] is True
    status, _ = await post(http, bridge.url, tok, "/api/session/local", {"id": "x", "libraryItemId": "w-nope_a-nope", "currentTime": 1})
    assert status == 404


async def test_a_batch_progress_update_is_applied_oldest_first(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    queue = [{"libraryItemId": BOOK, "currentTime": t, "isFinished": False, "lastUpdate": now_ms(t - 100)} for t in (30.0, 10.0, 20.0)]
    queue.append({"libraryItemId": "pod_sh-1", "episodeId": "ep-1", "currentTime": 12.0, "lastUpdate": now_ms(-5)})
    queue.append({"libraryItemId": "w-nope_a-nope", "currentTime": 1.0, "lastUpdate": now_ms(-50)})   # skipped, not fatal
    status, _ = await post(http, bridge.url, tok, "/api/me/progress/batch/update", queue, "PATCH")
    assert status == 200
    assert positions_written(fake) == [10.0, 20.0, 30.0]
    assert (await progress(http, bridge.url, tok))["currentTime"] == 30.0
    assert fake.episodes["alice"]["ep-1"]["position"] == 12.0
    assert (await post(http, bridge.url, tok, "/api/me/progress/batch/update", [], "PATCH"))[0] == 400


async def test_a_separated_users_offline_queue_takes_only_their_own_item_ids(start_bridge, http, fake):
    b = await start_bridge(BRIDGE_USER_BOB_SEPARATE_ITEMS="1")
    bob = await token_for(http, b.url, "bob")
    status, body = await post(http, b.url, bob, "/api/session/local-all", {"sessions": [
        {"id": "s1", "libraryItemId": BOOK, "currentTime": 9.0, "duration": 90.0, "updatedAt": now_ms(-2)},
        {"id": "s2", "libraryItemId": "bob~" + BOOK, "currentTime": 33.0, "duration": 90.0, "updatedAt": now_ms(-1)}]})
    assert status == 200 and [r["success"] for r in body["results"]] == [False, True]
    assert fake.progress["bob"]["a-single"]["position"] == 33.0 and fake.progress["alice"] == {}


@pytest.mark.parametrize("value,expected", [(1700000000000, 1700000000.0), (1700000000.5, 1700000000.5), (None, None),
                                            ("x", None), (0, None), (-5, None), (float("nan"), None)])
def test_client_timestamps_are_read_as_milliseconds(value, expected):
    assert client_time(value) == expected
