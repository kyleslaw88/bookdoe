"""Bridge behaviour that the client library does not exercise: accounts, safety, durations, errors."""

from __future__ import annotations

import asyncio
import json
import logging
import aiohttp
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from bridge_abs import config

from .conftest import API_KEY_ALICE, PASSWORDS


async def token_for(http, url, user="alice") -> str:
    async with http.post(url + "/login", json={"username": user, "password": PASSWORDS[user]}) as r:
        assert r.status == 200
        return (await r.json())["user"]["token"]


def auth(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


# ---------------------------------------------------------------- unknown endpoints and errors
async def test_unknown_endpoints_answer_a_clean_404_json_never_a_500(bridge, http):
    tok = await token_for(http, bridge.url)
    for method, path in [("GET", "/api/nothing"), ("POST", "/api/items/x/unknown"), ("PATCH", "/api/zzz"),
                         ("DELETE", "/api/me/listening-sessions/1"), ("GET", "//api/libraries/lib-books/unknown"),
                         ("GET", "/totally/else"), ("GET", "/api/collections/c1"), ("GET", "/api/libraries/none")]:
        async with http.request(method, bridge.url + path, headers=auth(tok), json={} if method != "GET" else None) as r:
            assert r.status == 404, (method, path, r.status)
            assert r.content_type == "application/json"
            assert "error" in await r.json()


async def test_double_slash_api_paths_work(bridge, http):
    tok = await token_for(http, bridge.url)
    async with http.get(bridge.url + "//api/libraries", headers=auth(tok)) as r:
        assert r.status == 200 and len((await r.json())["libraries"]) == 2


async def test_a_bad_json_body_is_a_400_not_a_crash(bridge, http):
    tok = await token_for(http, bridge.url)
    async with http.post(bridge.url + "/api/items/batch/get", data=b"{not json", headers={**auth(tok), "Content-Type": "application/json"}) as r:
        assert r.status == 400 and "error" in await r.json()


async def test_one_broken_item_is_skipped_and_logged_not_fatal(bridge, http, fake, caplog):
    caplog.set_level(logging.INFO, logger="bridge")
    tok = await token_for(http, bridge.url)
    fake.broken_works.add("w-multi")
    ids = ["w-single_a-single", "w-multi_a-multi", "w-done_a-done", "w-gone_a-gone", "pod_missing"]
    async with http.post(bridge.url + "/api/items/batch/get", json={"libraryItemIds": ids}, headers=auth(tok)) as r:
        assert r.status == 200
        got = [i["id"] for i in (await r.json())["libraryItems"]]
    assert got == ["w-single_a-single", "w-done_a-done"]
    assert "w-multi_a-multi skipped" in caplog.text
    async with http.get(bridge.url + "/api/libraries/lib-books/items?limit=50", headers=auth(tok)) as r:
        assert r.status == 200 and (await r.json())["total"] == 5   # the list itself does not depend on the broken item
    async with http.get(bridge.url + "/api/me", headers=auth(tok)) as r:
        assert r.status == 200


async def test_bookdoe_down_gives_a_json_502_not_a_traceback(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    fake.down = True
    async with http.get(bridge.url + "/api/me", headers=auth(tok)) as r:
        assert r.status == 502 and "error" in await r.json()
    fake.down = False
    async with http.get(bridge.url + "/api/me", headers=auth(tok)) as r:
        assert r.status == 200


async def test_a_refused_bookdoe_token_does_not_echo_the_token(start_bridge, http):
    b = await start_bridge(BRIDGE_USER_ALICE_BOOKDOE_TOKEN="alxd_revoked_token_value")
    tok = await token_for(http, b.url)
    async with http.get(b.url + "/api/me", headers=auth(tok)) as r:
        text = await r.text()
        assert r.status == 502 and "alxd_revoked_token_value" not in text


async def test_session_calls_for_an_unknown_session_are_404(bridge, http):
    tok = await token_for(http, bridge.url)
    for method, path in [("GET", "/api/session/nope"), ("POST", "/api/session/nope/sync"), ("POST", "/api/session/nope/close")]:
        async with http.request(method, bridge.url + path, headers=auth(tok), json={}) as r:
            assert r.status == 404 and r.content_type == "application/json"


# ---------------------------------------------------------------- accounts
async def test_two_users_have_their_own_catalogue_progress_and_sessions(bridge, http, fake):
    alice, bob = await token_for(http, bridge.url), await token_for(http, bridge.url, "bob")
    assert alice != bob
    async with http.get(bridge.url + "/api/libraries/lib-books/items?limit=50", headers=auth(bob)) as r:
        ids = {i["id"] for i in (await r.json())["results"]}
    assert "w-hidden_a-hidden" not in ids and "w-single_a-single" in ids   # what bookdoe shows bob's account
    async with http.get(bridge.url + "/api/libraries/lib-books/items?limit=50", headers=auth(alice)) as r:
        assert "w-hidden_a-hidden" in {i["id"] for i in (await r.json())["results"]}

    async with http.post(bridge.url + "/api/items/w-single_a-single/play", json={}, headers=auth(bob)) as r:
        sid = (await r.json())["id"]
        assert (await r.json())["userId"] == "user-bob"
    async with http.post(bridge.url + f"/api/session/{sid}/sync", json={"currentTime": 12.0}, headers=auth(bob)) as r:
        assert r.status == 200
    assert fake.progress["bob"]["a-single"]["position"] == 12.0 and fake.progress["alice"] == {}
    last = [w for w in fake.writes("PUT")][-1]
    assert last["auth"] == "Bearer alxd_bob_token"            # bob's writes carry bob's bookdoe token only
    async with http.get(bridge.url + f"/api/session/{sid}", headers=auth(alice)) as r:
        assert r.status == 404                                  # alice cannot see or drive bob's session
    async with http.post(bridge.url + f"/api/session/{sid}/sync", json={"currentTime": 1.0}, headers=auth(alice)) as r:
        assert r.status == 404
    assert fake.progress["bob"]["a-single"]["position"] == 12.0


async def test_three_users_can_be_configured(start_bridge, http, settings):
    b = await start_bridge(BRIDGE_USERS="alice,bob,carol", BRIDGE_USER_CAROL_PASSWORD="carol-bridge-password",
                           BRIDGE_USER_CAROL_BOOKDOE_TOKEN="alxd_carol_token")
    async with http.post(b.url + "/login", json={"username": "carol", "password": "carol-bridge-password"}) as r:
        assert r.status == 200 and (await r.json())["user"]["username"] == "carol"
    assert sorted(b.bridge.accounts) == ["alice", "bob", "carol"]


def test_config_validation(tmp_path, settings):
    base = dict(settings)
    for key, text in [("BRIDGE_BOOKDOE_URL", "BRIDGE_BOOKDOE_URL"), ("BRIDGE_USERS", "BRIDGE_USERS"),
                      ("BRIDGE_USER_ALICE_BOOKDOE_TOKEN", "BOOKDOE_TOKEN")]:
        broken = {k: v for k, v in base.items() if k != key}
        with pytest.raises(config.ConfigError, match=text):
            config.load(broken)
    with pytest.raises(config.ConfigError, match="PASSWORD or"):
        config.load({k: v for k, v in base.items() if k not in ("BRIDGE_USER_BOB_PASSWORD",)})
    with pytest.raises(config.ConfigError, match="share a credential"):
        config.load({**base, "BRIDGE_USER_BOB_PASSWORD": base["BRIDGE_USER_ALICE_PASSWORD"]})
    with pytest.raises(config.ConfigError, match="twice"):
        config.load({**base, "BRIDGE_USERS": "alice,ALICE"})
    with pytest.raises(config.ConfigError, match="shorter"):
        config.load({**base, "BRIDGE_USER_ALICE_API_KEY": "short"})


def test_secrets_can_come_from_files_and_the_bind_address_is_configurable(tmp_path, settings):
    tokfile = tmp_path / "alice.tok"
    tokfile.write_text("alxd_from_file\n")
    cfg = config.load({**{k: v for k, v in settings.items() if k != "BRIDGE_USER_ALICE_BOOKDOE_TOKEN"},
                       "BRIDGE_USER_ALICE_BOOKDOE_TOKEN_FILE": str(tokfile), "BRIDGE_HOST": "198.51.100.5", "BRIDGE_PORT": "9999"})
    assert cfg.users[0].bookdoe_token == "alxd_from_file"
    assert (cfg.host, cfg.port) == ("198.51.100.5", 9999)
    default = config.load({k: v for k, v in settings.items() if k not in ("BRIDGE_HOST", "BRIDGE_PORT")})
    assert default.host == "127.0.0.1"           # never "all interfaces" unless asked for
    assert "alxd_from_file" not in repr(cfg)


async def test_repeated_failed_logins_are_throttled(start_bridge, http):
    b = await start_bridge(BRIDGE_LOGIN_MAX_FAILURES="3")
    for _ in range(3):
        async with http.post(b.url + "/login", json={"username": "alice", "password": "x"}) as r:
            assert r.status == 401
    async with http.post(b.url + "/login", json={"username": "alice", "password": PASSWORDS["alice"]}) as r:
        assert r.status == 429


async def test_refresh_hands_back_the_same_token_and_rejects_a_bad_one(bridge, http):
    tok = await token_for(http, bridge.url)
    async with http.post(bridge.url + "/auth/refresh", headers={"x-refresh-token": tok}) as r:
        body = await r.json()
        assert r.status == 200 and body["user"]["accessToken"] == tok and body["user"]["refreshToken"] == tok
    async with http.post(bridge.url + "/auth/refresh", headers={"x-refresh-token": "bad"}) as r:
        assert r.status == 401


# ---------------------------------------------------------------- safety: no credential in a URL, a log or on disk
async def test_the_bookdoe_token_is_never_in_a_response_url_log_or_the_data_dir(bridge, http, fake, datadir, caplog):
    caplog.set_level(logging.DEBUG)
    tok = await token_for(http, bridge.url)
    seen = []
    for path in ["/api/libraries", "/api/libraries/lib-books/items?limit=50", "/api/me", "/api/libraries/lib-books/personalized",
                 "/api/items/w-single_a-single?expanded=1", "/api/items/pod_sh-1?expanded=1", "/api/libraries/lib-books/authors"]:
        async with http.get(bridge.url + path, headers=auth(tok)) as r:
            seen.append(await r.text())
    async with http.post(bridge.url + "/api/items/w-multi_a-multi/play", json={}, headers=auth(tok)) as r:
        play = await r.text()
        session = json.loads(play)
    seen.append(play)
    for text in seen:
        assert "alxd_" not in text
    # nor does the item "cover"/stream URL carry any token; the stream key is the credential
    for t in session["audioTracks"]:
        assert "token" not in t["contentUrl"] and "alxd_" not in t["contentUrl"]
    async with http.get(bridge.url + session["audioTracks"][0]["contentUrl"]) as r:   # no Authorization, no ?token=
        assert r.status == 200
    key = session["audioTracks"][0]["contentUrl"].split("/")[3]
    assert "alxd_" not in caplog.text and key not in caplog.text and tok not in caplog.text
    for p in datadir.iterdir():
        assert "alxd_" not in p.read_text(), p.name
        assert "alice-bridge-password" not in p.read_text()
    key_file = datadir / "signing.key"
    assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600


async def test_stream_urls_are_per_session_unguessable_and_end_with_the_session(bridge, http):
    tok = await token_for(http, bridge.url)
    urls = []
    for _ in range(2):
        async with http.post(bridge.url + "/api/items/w-multi_a-multi/play", json={"deviceInfo": {"deviceId": f"d{_}"}}, headers=auth(tok)) as r:
            s = await r.json()
        urls.append((s["id"], s["audioTracks"][0]["contentUrl"]))
    assert urls[0][1].split("/")[3] != urls[1][1].split("/")[3]
    assert len(urls[0][1].split("/")[3]) >= 32
    async with http.get(bridge.url + "/bridge/stream/guess/0") as r:
        assert r.status == 404
    async with http.get(bridge.url + urls[0][1].rsplit("/", 1)[0] + "/9") as r:
        assert r.status == 404                                  # no such track
    async with http.get(bridge.url + "/bridge/media/w-multi_a-multi/0") as r:
        assert r.status == 401                                  # the per-item route needs a bridge credential
    async with http.get(bridge.url + "/bridge/media/w-multi_a-multi/0", headers=auth(tok)) as r:
        assert r.status == 200
    async with http.post(bridge.url + f"/api/session/{urls[0][0]}/close", json={}, headers=auth(tok)) as r:
        assert r.status == 200
    async with http.get(bridge.url + urls[0][1]) as r:
        assert r.status == 404                                  # closed: the URL is dead
    async with http.get(bridge.url + urls[1][1]) as r:
        assert r.status == 200


async def test_one_open_session_per_device_id(bridge, http):
    tok = await token_for(http, bridge.url)
    ids = []
    for _ in range(3):
        async with http.post(bridge.url + "/api/items/w-single_a-single/play", json={"deviceInfo": {"deviceId": "same"}}, headers=auth(tok)) as r:
            ids.append((await r.json())["id"])
    assert list(bridge.bridge.store.sessions) == [ids[-1]]


async def test_covers_need_a_credential_and_never_leak_the_bookdoe_token(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    async with http.get(bridge.url + "/api/items/w-single_a-single/cover") as r:
        assert r.status == 401
    async with http.get(bridge.url + "/api/items/w-single_a-single/cover", params={"token": tok}) as r:
        assert r.status == 200 and r.content_type == "image/jpeg"
    async with http.get(bridge.url + "/api/items/pod_sh-1/cover", headers=auth(tok)) as r:
        assert r.status == 200
    assert all(q["auth"] == "Bearer alxd_alice_token" and "token" not in q["qs"] for q in fake.requests)


# ---------------------------------------------------------------- durations
async def test_missing_durations_are_measured_once_and_cached_on_disk(start_bridge, http, fake, datadir, settings):
    b = await start_bridge()
    tok = await token_for(http, b.url)
    async with http.post(b.url + "/api/items/batch/get", json={"libraryItemIds": ["w-nodur_a-nodur", "w-single_a-single"]}, headers=auth(tok)) as r:
        items = {i["id"]: i for i in (await r.json())["libraryItems"]}
    nodur = items["w-nodur_a-nodur"]
    # the fake ffprobe reads the bytes it is given and reports size/1000: 20000 and 30000 bytes
    assert [t["duration"] for t in nodur["media"]["tracks"]] == [20.0, 30.0]
    assert [t["startOffset"] for t in nodur["media"]["tracks"]] == [0.0, 20.0] and nodur["media"]["duration"] == 50.0
    # bookdoe's own value is used when it has one: no probe read for that file
    assert items["w-single_a-single"]["media"]["duration"] == 90.0
    fetched = {q["path"].rsplit("/", 1)[1] for q in fake.requests if "/files/" in q["path"]}
    assert fetched == {"f-n1", "f-n2"}
    cached = json.loads((datadir / "durations.json").read_text())
    assert cached["files"] == {"f-n1": 20.0, "f-n2": 30.0}

    # restart with an ffprobe that cannot run: the cache answers, nothing is read again
    await b.stop()
    n_files = len([q for q in fake.requests if "/files/" in q["path"]])
    b2 = await start_bridge(BRIDGE_FFPROBE="/nonexistent/ffprobe")
    async with http.get(b2.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        assert (await r.json())["media"]["duration"] == 50.0
    assert len([q for q in fake.requests if "/files/" in q["path"]]) == n_files


@pytest.mark.parametrize("out", ["12.5\n", "N/A\n12.5\n", "12.5\n\n", "12.5,\n7.0\n", "N/A\n3.0\n12.5\n"])
def test_ffprobe_output_is_parsed_whatever_the_container_prints(out):
    from bridge_abs.service import Prober  # noqa: PLC0415
    assert Prober.parse_duration(out) == 12.5


@pytest.mark.parametrize("out", ["", "\n", "N/A\n", "0.0\n"])
def test_ffprobe_output_without_a_duration_is_a_value_error_not_an_index_error(out):
    from bridge_abs.service import Prober  # noqa: PLC0415
    with pytest.raises(ValueError):
        Prober.parse_duration(out)


async def test_a_file_whose_first_probe_prints_nothing_is_measured_by_the_deeper_second_probe(start_bridge, http, tmp_path, ffprobe):
    """The 21 books of #786: ffprobe printed nothing for the plain call (the log said IndexError)."""
    picky = tmp_path / "picky-ffprobe"
    picky.write_text("#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = -probesize ] && exec " + ffprobe + " \"$@\"; done\n"
                     "echo 'moov atom not found' >&2\nexit 1\n")
    picky.chmod(picky.stat().st_mode | stat.S_IEXEC)
    b = await start_bridge(BRIDGE_FFPROBE=str(picky))
    tok = await token_for(http, b.url)
    async with http.get(b.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        assert (await r.json())["media"]["duration"] == 50.0


async def test_a_probe_failure_is_logged_with_ffprobes_own_message(start_bridge, http, tmp_path, caplog):
    bad = tmp_path / "bad-ffprobe"
    bad.write_text("#!/bin/sh\necho 'Connection refused' >&2\nexit 1\n")
    bad.chmod(bad.stat().st_mode | stat.S_IEXEC)
    b = await start_bridge(BRIDGE_FFPROBE=str(bad), BRIDGE_PROBE_WAIT="5")
    tok = await token_for(http, b.url)
    with caplog.at_level(logging.WARNING, logger="bridge"):
        async with http.get(b.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
            assert r.status == 200
    assert "Connection refused" in caplog.text and "IndexError" not in caplog.text


async def test_seek_and_resume_work_across_parts_of_a_book_bookdoe_had_no_durations_for(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    fake.seed_progress("alice", "w-nodur", "a-nodur", "f-n2", 5.0, 0.5)     # part 2 + 5 s, part 1 is 20 s long
    async with http.post(bridge.url + "/api/items/w-nodur_a-nodur/play", json={}, headers=auth(tok)) as r:
        s = await r.json()
    assert s["startTime"] == 25.0 and s["duration"] == 50.0
    async with http.post(bridge.url + f"/api/session/{s['id']}/sync", json={"currentTime": 10.0}, headers=auth(tok)) as r:
        assert r.status == 200
    row = fake.progress["alice"]["a-nodur"]
    assert (row["file_id"], row["position"]) == ("f-n1", 10.0)


async def test_an_unmeasurable_multi_file_book_writes_nothing_and_does_not_fail(start_bridge, http, fake):
    b = await start_bridge(BRIDGE_FFPROBE="/nonexistent/ffprobe", BRIDGE_PROBE_WAIT="5")
    tok = await token_for(http, b.url)
    async with http.post(b.url + "/api/items/w-nodur_a-nodur/play", json={}, headers=auth(tok)) as r:
        s = await r.json()
    assert r.status == 200 and s["duration"] == 0.0
    async with http.post(b.url + f"/api/session/{s['id']}/sync", json={"currentTime": 10.0}, headers=auth(tok)) as r:
        assert r.status == 200
    assert fake.writes("PUT") == []


async def test_durations_learned_later_move_the_items_updated_time(bridge, http):
    tok = await token_for(http, bridge.url)
    async with http.get(bridge.url + "/api/libraries/lib-books/items?limit=50", headers=auth(tok)) as r:
        before = next(i for i in (await r.json())["results"] if i["id"] == "w-nodur_a-nodur")
    assert before["media"]["duration"] == 0.0
    async with http.get(bridge.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        assert r.status == 200
    async with http.get(bridge.url + "/api/libraries/lib-books/items?limit=50", headers=auth(tok)) as r:
        after = next(i for i in (await r.json())["results"] if i["id"] == "w-nodur_a-nodur")
    assert after["media"]["duration"] == 50.0 and after["updatedAt"] > before["updatedAt"]


# ---------------------------------------------------------------- progress edge cases
async def test_items_in_progress_lists_what_bookdoe_continues(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p1", 5.0, 0.1)
    async with http.get(bridge.url + "/api/me/items-in-progress", headers=auth(tok)) as r:
        assert [i["id"] for i in (await r.json())["libraryItems"]] == ["w-multi_a-multi"]


async def test_api_key_user_is_the_same_account_as_the_password_user(bridge, http, fake):
    fake.seed_progress("alice", "w-multi", "a-multi", "f-p1", 5.0, 0.1)
    async with http.get(bridge.url + "/api/me", headers=auth(API_KEY_ALICE)) as r:
        me = await r.json()
    assert me["username"] == "alice" and any(p["libraryItemId"] == "w-multi_a-multi" for p in me["mediaProgress"])


# ---------------------------------------------------------------- shelf refusal and per-user items
async def test_an_item_outside_the_logged_in_users_shelf_is_refused_whatever_the_route(bridge, http, fake):
    bob = await token_for(http, bridge.url, "bob")
    h = auth(bob)
    for method, path in [("GET", "/api/items/w-hidden_a-hidden"), ("GET", "/api/items/w-hidden_a-hidden/cover"),
                         ("POST", "/api/items/w-hidden_a-hidden/play"), ("GET", "/bridge/media/w-hidden_a-hidden/0"),
                         ("GET", "/api/me/progress/w-hidden_a-hidden")]:
        async with http.request(method, bridge.url + path, headers=h, json={} if method == "POST" else None) as r:
            assert r.status == 404, (method, path, r.status)
    async with http.patch(bridge.url + "/api/me/progress/w-hidden_a-hidden", headers=h, json={"currentTime": 5.0}) as r:
        assert r.status in (404, 200)
    assert "a-hidden" not in fake.progress["bob"] and "a-hidden" not in fake.progress["alice"]
    async with http.post(bridge.url + "/api/items/batch/get", headers=h, json={"libraryItemIds": ["w-hidden_a-hidden"]}) as r:
        assert (await r.json())["libraryItems"] == []


async def test_per_user_item_ids_and_titles_are_off_by_default_and_on_per_user(start_bridge, http, fake):
    b = await start_bridge(BRIDGE_USER_BOB_SEPARATE_ITEMS="1")
    alice, bob = await token_for(http, b.url), await token_for(http, b.url, "bob")
    async with http.get(b.url + "/api/libraries/lib-books/items?limit=50", headers=auth(alice)) as r:
        a_items = {i["id"]: i["media"]["metadata"]["title"] for i in (await r.json())["results"]}
    async with http.get(b.url + "/api/libraries/lib-books/items?limit=50", headers=auth(bob)) as r:
        b_items = {i["id"]: i["media"]["metadata"]["title"] for i in (await r.json())["results"]}
    assert a_items["w-single_a-single"] == "Single File"                       # alice: untouched
    assert b_items["bob~w-single_a-single"] == "Bob: Single File"              # bob: own id and own title
    assert not any(i.startswith("w-") for i in b_items)


async def test_separated_user_plays_and_writes_progress_only_to_own_account_with_ids_round_tripping(start_bridge, http, fake):
    b = await start_bridge(BRIDGE_USER_BOB_SEPARATE_ITEMS="1")
    alice, bob = await token_for(http, b.url), await token_for(http, b.url, "bob")
    iid = "bob~w-single_a-single"
    async with http.get(b.url + f"/api/items/{iid}", headers=auth(bob)) as r:
        item = await r.json()
    assert item["id"] == iid and item["media"]["metadata"]["title"] == "Bob: Single File"
    assert all(t["contentUrl"].startswith(f"/bridge/media/{iid}/") for t in item["media"]["tracks"])
    async with http.get(b.url + item["media"]["tracks"][0]["contentUrl"], headers=auth(bob)) as r:
        assert r.status == 200
    async with http.get(b.url + "/bridge/media/w-single_a-single/0", headers=auth(bob)) as r:
        assert r.status == 404                                                  # a bare bookdoe id is refused
    async with http.post(b.url + f"/api/items/{iid}/play", json={}, headers=auth(bob)) as r:
        s = await r.json()
    assert s["libraryItemId"] == iid and s["displayTitle"] == "Bob: Single File"
    async with http.post(b.url + f"/api/session/{s['id']}/sync", json={"currentTime": 21.0}, headers=auth(bob)) as r:
        assert r.status == 200
    assert fake.progress["bob"]["a-single"]["position"] == 21.0 and fake.progress["alice"] == {}
    async with http.get(b.url + "/api/me", headers=auth(bob)) as r:
        prog = (await r.json())["mediaProgress"]
    assert iid in [p["libraryItemId"] for p in prog] and all(p["libraryItemId"].startswith("bob~") for p in prog)
    async with http.get(b.url + "/api/items/alice~w-single_a-single", headers=auth(bob)) as r:
        assert r.status == 404                                                  # another person's id
    async with http.get(b.url + "/api/items/w-single_a-single", headers=auth(alice)) as r:
        assert r.status == 200


# ---------------------------------------------------------------- #768: defects from the end-to-end run
async def _play(http, url, tok, item="w-single_a-single") -> str:
    async with http.post(f"{url}/api/items/{item}/play", json={}, headers=auth(tok)) as r:
        return (await r.json())["id"]


async def _sync(http, url, tok, sid, t, what="sync"):
    async with http.post(f"{url}/api/session/{sid}/{what}", json={"currentTime": t} if t is not None else {}, headers=auth(tok)) as r:
        return r.status


def _fractional_book(fake, dur=90.03):
    fake.cat["manifests"][("w-single", "a-single")] = ("m4b", [("f-single", dur, 9000)], [])
    next(a for w in fake.cat["works"] if w["id"] == "w-single" for a in w["assets"])["duration_seconds"] = dur


async def test_a_book_played_to_its_end_in_whole_seconds_is_saved_as_finished(bridge, http, fake):
    _fractional_book(fake)
    tok = await token_for(http, bridge.url)
    sid = await _play(http, bridge.url, tok)
    assert await _sync(http, bridge.url, tok, sid, 60.0) == 200
    assert fake.progress["alice"]["a-single"]["percent"] < 0.999            # mid-book is not finished
    assert await _sync(http, bridge.url, tok, sid, 89.0) == 200             # MA reports 89 for a 90.03 s book
    assert fake.progress["alice"]["a-single"]["percent"] == 1.0
    assert await _sync(http, bridge.url, tok, sid, 85.0) == 200             # three seconds from the end is not the end
    assert fake.progress["alice"]["a-single"]["percent"] < 0.999


async def test_closing_a_session_near_the_end_saves_it_as_finished(bridge, http, fake):
    _fractional_book(fake)
    tok = await token_for(http, bridge.url)
    sid = await _play(http, bridge.url, tok)
    assert await _sync(http, bridge.url, tok, sid, 88.5, "close") == 200
    assert fake.progress["alice"]["a-single"]["percent"] == 1.0
    assert await _sync(http, bridge.url, tok, sid, 1.0) == 404               # the session is gone


async def test_a_hanging_bookdoe_fails_a_catalogue_call_in_seconds_not_minutes(start_bridge, http, fake):
    b = await start_bridge(BRIDGE_API_TIMEOUT="0.5")
    tok = await token_for(http, b.url)
    fake.hang = True
    try:
        t0 = time.monotonic()
        async with http.get(b.url + "/api/me", headers=auth(tok)) as r:
            assert r.status == 502 and "error" in await r.json()
        assert time.monotonic() - t0 < 5
    finally:
        fake.hang = False


async def test_streams_keep_the_long_timeout_while_api_calls_get_the_short_one(bridge):
    bd = bridge.bridge.accounts["alice"].bd
    assert bd._api_timeout.total == 15.0 and bd._api_timeout.sock_connect == 5.0   # noqa: SLF001
    assert bridge.bridge.http.timeout.total == 600


async def test_progress_bookdoe_missed_while_down_is_retried_on_the_next_sync(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    sid = await _play(http, bridge.url, tok)
    fake.down = True
    assert await _sync(http, bridge.url, tok, sid, 40.0) == 502
    fake.down = False
    assert "a-single" not in fake.progress["alice"]
    assert await _sync(http, bridge.url, tok, sid, 41.0) == 200
    assert fake.progress["alice"]["a-single"]["position"] == 41.0


async def test_the_last_unsent_position_is_retried_when_the_session_closes(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    sid = await _play(http, bridge.url, tok)
    fake.down = True
    assert await _sync(http, bridge.url, tok, sid, 40.0) == 502
    assert await _sync(http, bridge.url, tok, sid, None, "close") == 502     # still down: the session stays open
    fake.down = False
    assert await _sync(http, bridge.url, tok, sid, None, "close") == 200     # close without a position retries the saved one
    assert fake.progress["alice"]["a-single"]["position"] == 40.0
    assert await _sync(http, bridge.url, tok, sid, 1.0) == 404


async def test_a_client_hanging_up_mid_stream_is_not_an_error(bridge, http, fake, caplog, monkeypatch):
    from bridge_abs import bookdoe

    class HungUp(bookdoe.web.StreamResponse):
        async def write(self, data):
            self._req.transport.close()   # what a real hang-up does to the connection
            raise ConnectionResetError("Cannot write to closing transport")

    monkeypatch.setattr(bookdoe.web, "StreamResponse", HungUp)
    tok = await token_for(http, bridge.url)
    async with http.post(bridge.url + "/api/items/w-multi_a-multi/play", json={}, headers=auth(tok)) as r:
        url = (await r.json())["audioTracks"][0]["contentUrl"]
    caplog.set_level(logging.DEBUG)
    async with http.get(bridge.url + url) as r:
        with pytest.raises(Exception):  # noqa: B017 - the body is cut short; only the logging matters here
            await r.read()
    assert not [x for x in caplog.records if x.levelno >= logging.WARNING], caplog.text
    assert "closed the stream" in caplog.text


BIG = 20_000_000  # far more than the socket buffers hold, so the proxy is still writing when the client resets


def _add_big_file(fake) -> None:
    fake.cat["manifests"][("w-nodur", "a-nodur")][1].append(("f-big", None, BIG))


@pytest.mark.parametrize("rst", [True, False], ids=["rst", "fin"])
async def test_ffprobe_resetting_the_probe_stream_mid_body_is_not_a_500_or_a_traceback(bridge, fake, caplog, rst):
    """#789: ffprobe reads what it needs and closes. A raw client reads part of a 20 MB body, then resets the socket."""
    import socket
    import struct

    _add_big_file(fake)
    b = bridge.runner.app["bridge"]
    b.prober.keys["k789"] = (b.accounts["alice"].bd, "/api/v1/library/w-nodur/files/f-big")
    caplog.set_level(logging.DEBUG)
    reader, writer = await asyncio.open_connection("127.0.0.1", bridge.port)
    writer.write(b"GET /bridge/probe/k789 HTTP/1.1\r\nHost: x\r\n\r\n")
    head = await reader.readuntil(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200"), head
    await reader.readexactly(1000)  # mid-body
    if rst:
        sock = writer.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close sends RST
    writer.transport.abort() if rst else writer.close()
    for _ in range(100):
        if "closed the stream" in caplog.text:
            break
        await asyncio.sleep(0.05)
    assert "closed the stream" in caplog.text, caplog.text
    assert not [x for x in caplog.records if x.levelno >= logging.WARNING], caplog.text
    assert "unhandled error" not in caplog.text and "Traceback" not in caplog.text


async def test_a_book_whose_probe_stream_resets_is_still_measured_by_the_ranged_read(start_bridge, http, fake, tmp_path, caplog):
    """#789: the first ffprobe call reads a little and hangs up (no duration); the deeper call reads the size with a
    Range request. Drives the real Prober against the real probe proxy, no stubs."""
    _add_big_file(fake)
    shim = tmp_path / "reset-ffprobe"
    shim.write_text(f"""#!{sys.executable}
import sys, urllib.request
url = sys.argv[-1]
if "-probesize" not in sys.argv:
    r = urllib.request.urlopen(url)
    r.read(1000)
    r.close()  # hang up mid-body, print nothing
    sys.exit(1)
req = urllib.request.Request(url, headers={{"Range": "bytes=0-0"}})
total = urllib.request.urlopen(req).headers["Content-Range"].rsplit("/", 1)[1]
print(int(total) / 1000000.0)
""")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    caplog.set_level(logging.DEBUG)
    b = await start_bridge(BRIDGE_FFPROBE=str(shim))
    tok = await token_for(http, b.url)
    async with http.get(b.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        durations = [t["duration"] for t in (await r.json())["media"]["tracks"]]
    assert durations[-1] == 20.0  # f-big: 20 000 000 bytes read by Range, after the first call was reset mid-body
    assert "closed the stream" in caplog.text  # the reset really happened
    assert "could not measure" not in caplog.text
    assert not [x for x in caplog.records if x.levelno >= logging.WARNING], caplog.text


async def test_a_file_with_no_container_duration_gets_size_over_bit_rate(start_bridge, http, fake, tmp_path, caplog):
    """#789: every duration attempt prints nothing; the size / bit rate estimate gives the book a length."""
    _add_big_file(fake)
    shim = tmp_path / "nodur-ffprobe"
    shim.write_text(f"""#!{sys.executable}
import sys
if "format=size,bit_rate" in sys.argv:
    print("20000000,8000000")
""")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    caplog.set_level(logging.DEBUG)
    b = await start_bridge(BRIDGE_FFPROBE=str(shim))
    tok = await token_for(http, b.url)
    async with http.get(b.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        durations = [t["duration"] for t in (await r.json())["media"]["tracks"]]
    assert durations[-1] == 20.0
    assert "could not measure" not in caplog.text


def _mp4_with_bad_chpl(seconds: int, scale: int = 1000, v1: bool = False) -> bytes:
    """ftyp, a large mdat, then a moov whose udta holds a malformed chpl: ffmpeg rejects it, the mvhd is valid."""
    import struct

    def box(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(body), kind) + body

    if v1:
        mvhd = box(b"mvhd", b"\x01\0\0\0" + bytes(16) + struct.pack(">IQ", scale, seconds * scale) + bytes(80))
    else:
        mvhd = box(b"mvhd", b"\0\0\0\0" + bytes(8) + struct.pack(">II", scale, seconds * scale) + bytes(80))
    udta = box(b"udta", box(b"chpl", b"\xff" * 7))
    return box(b"ftyp", b"M4A \0\0\0\0M4A ") + box(b"mdat", bytes(300_000)) + box(b"moov", mvhd + udta)


@pytest.mark.parametrize("v1", [False, True], ids=["mvhd-v0", "mvhd-v1"])
async def test_an_mp4_ffprobe_rejects_gets_its_duration_from_the_mvhd_atom(start_bridge, http, fake, tmp_path, caplog, v1):
    """#789: ffprobe says "Invalid data found" on a .m4b with a malformed chpl; the mvhd atom (read by ranged
    reads, moov after a big mdat) still gives the length. Fails without Prober._mp4_duration."""
    _add_big_file(fake)
    fake.blobs["f-big"] = _mp4_with_bad_chpl(4321, v1=v1)
    shim = tmp_path / "invalid-ffprobe"
    shim.write_text(f"""#!{sys.executable}
import sys
sys.stderr.write("Invalid data found when processing input\\n")
sys.exit(1)
""")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    caplog.set_level(logging.INFO)
    b = await start_bridge(BRIDGE_FFPROBE=str(shim))
    tok = await token_for(http, b.url)
    async with http.get(b.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        durations = [t["duration"] for t in (await r.json())["media"]["tracks"]]
    assert durations[-1] == 4321.0
    assert "mvhd" in caplog.text
    assert not [x for x in caplog.records if x.levelno >= logging.WARNING], caplog.text


async def test_a_file_ffprobe_rejects_as_invalid_data_is_info_not_a_warning(start_bridge, http, fake, tmp_path, caplog):
    """#789: 44 files made ffprobe say "Invalid data found" on every attempt; that is the file, so no WARNING."""
    _add_big_file(fake)
    shim = tmp_path / "invalid-ffprobe"
    shim.write_text(f"""#!{sys.executable}
import sys
sys.stderr.write("Invalid data found when processing input\\n")
sys.exit(1)
""")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    caplog.set_level(logging.INFO)
    b = await start_bridge(BRIDGE_FFPROBE=str(shim))
    tok = await token_for(http, b.url)
    async with http.get(b.url + "/api/items/w-nodur_a-nodur?expanded=1", headers=auth(tok)) as r:
        assert r.status == 200
    assert "is not readable audio" in caplog.text
    assert not [x for x in caplog.records if x.levelno >= logging.WARNING], caplog.text


async def test_probe_proxy_serves_range_requests_so_ffprobe_can_read_the_end_of_a_file(bridge, http):
    """#789: a file whose duration sits at the end needs a ranged read; the probe proxy forwards Range."""
    b = bridge.runner.app["bridge"]
    b.prober.keys["k789r"] = (b.accounts["alice"].bd, "/api/v1/library/w-multi/files/f-p1")
    async with http.get(bridge.url + "/bridge/probe/k789r", headers={"Range": "bytes=1-2"}) as r:
        assert r.status == 206
        assert r.headers["Content-Range"].startswith("bytes 1-2/")
        assert len(await r.read()) == 2


def test_sigterm_stops_the_bridge_promptly_and_cleanly(settings, tmp_path):
    import signal
    import subprocess
    import sys
    import urllib.request

    env = {**os.environ, **settings, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    proc = subprocess.Popen([sys.executable, "-m", "bridge_abs"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{settings['BRIDGE_PORT']}/healthcheck", timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("the bridge did not start")
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=8) == 0
        assert time.monotonic() - t0 < 5
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_new_book_can_stay_hidden_only_as_long_as_the_documented_cache_time():
    from bridge_abs import service
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    assert service.WORKS_TTL <= 15
    assert f"up to {int(service.WORKS_TTL)} seconds" in readme


def test_the_readme_variables_table_is_one_unbroken_table():
    lines = (Path(__file__).resolve().parents[1] / "README.md").read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("| Variable |"))
    end = next(i for i in range(start, len(lines)) if not lines[i].startswith("|"))
    assert end - start > 10 and "BRIDGE_LOG_LEVEL" in lines[end - 1]
    assert not any(ln.startswith("| `BRIDGE_") for ln in lines[end:])


async def test_catalogue_calls_retry_through_a_brief_bookdoe_restart(start_bridge, http, fake, monkeypatch):
    from bridge_abs.bookdoe import Bookdoe
    monkeypatch.setattr(Bookdoe, "RETRY_DELAYS", (0.1,) * 6)
    b = await start_bridge()
    tok = await token_for(http, b.url)
    fake.down = True
    asyncio.get_running_loop().call_later(0.25, setattr, fake, "down", False)
    async with http.get(b.url + "/api/libraries/lib-books/items?limit=50", headers=auth(tok)) as r:
        assert r.status == 200


async def test_catalogue_calls_give_up_after_the_retries(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    fake.down = True
    async with http.get(bridge.url + "/api/libraries/lib-books/items?limit=50", headers=auth(tok)) as r:
        assert r.status == 502


async def test_healthz_is_public_like_healthcheck(bridge, http):
    for path in ("/healthz", "/healthcheck", "/ping"):
        async with http.get(bridge.url + path) as r:
            assert r.status == 200, path


async def test_the_four_slash_api_me_path_is_handled(bridge, http):
    tok = await token_for(http, bridge.url)
    async with http.get(bridge.url + "////api/me", headers=auth(tok)) as r:
        assert r.status == 200
