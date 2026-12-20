"""#213: the Audiobookshelf media routes third-party players use, on top of Music Assistant's per-session stream:
`/api/items/:id/file/:ino` (Plappa, Range, Bearer or `?token=`), `.../download` (offline download per file),
`/public/session/:id/track/:index` (the official app, ABS 2.22+), content types, chapters, no path traversal."""

from __future__ import annotations

import logging
import time

import pytest

from bridge_abs.app import scrub, unsafe_id

from .conftest import API_KEY_ALICE
from .fake_bookdoe import audio_bytes
from .test_bridge import auth, token_for

GIB = 2 ** 30


def sparse_file(path, size: int, at: int, marker: bytes):
    with open(path, "wb") as fh:
        fh.write(b"\x00\x00\x00\x20ftypM4B " if path.suffix == ".m4b" else b"ID3\x04\x00\x00\x00\x00\x00\x00")
        fh.truncate(size)
        fh.seek(at)
        fh.write(marker)
    return path


async def first_byte_and_body(http, url, **kw):
    started = time.perf_counter()
    async with http.get(url, **kw) as r:
        first = await r.content.readany()
        took = time.perf_counter() - started
        return r, took, first + await r.read()


def fake_bytes(fake, fid):
    for _, files, _ in fake.cat["manifests"].values():
        for f, _, size in files:
            if f == fid:
                return audio_bytes(size, hash(fid) % 200)
    raise KeyError(fid)


# ---------------------------------------------------------------- /api/items/:id/file/:ino
@pytest.mark.parametrize("name,ctype,fid,item", [("large.m4b", "audio/mp4", "f-single", "w-single_a-single"),
                                                  ("large.mp3", "audio/mpeg", "f-p2", "w-multi_a-multi")])
async def test_a_range_in_the_middle_of_a_large_file_seeks_with_its_type_and_a_quick_first_byte(
        bridge, http, fake, tmp_path, name, ctype, fid, item):
    size, mid, marker = 3 * GIB, 3 * GIB // 2 + 777, bytes(range(256)) * 256
    fake.on_disk[fid] = sparse_file(tmp_path / name, size, mid, marker)
    tok = await token_for(http, bridge.url)
    url = f"{bridge.url}/api/items/{item}/file/{fid}"
    await first_byte_and_body(http, url, headers={**auth(tok), "Range": "bytes=0-1"})  # warm the bookdoe connection
    r, took, body = await first_byte_and_body(http, url, headers={**auth(tok), "Range": f"bytes={mid}-{mid + len(marker) - 1}"})
    assert r.status == 206
    assert r.headers["Content-Type"] == ctype
    assert r.headers["Content-Range"] == f"bytes {mid}-{mid + len(marker) - 1}/{size}"
    assert r.headers["Accept-Ranges"] == "bytes"
    assert body == marker
    assert took < 0.5, f"first byte after {took * 1000:.0f} ms"
    assert fake.requests[-1]["range"] == f"bytes={mid}-{mid + len(marker) - 1}"
    assert fake.requests[-1]["auth"] == "Bearer alxd_alice_token" and "token" not in fake.requests[-1]["qs"]


async def test_the_file_route_takes_the_bearer_header_or_the_query_token_and_nothing_else(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    url = bridge.url + "/api/items/w-single_a-single/file/f-single"
    async with http.get(url, headers=auth(tok)) as r:
        assert r.status == 200 and await r.read() == fake_bytes(fake, "f-single")
    async with http.get(url, params={"token": tok}, headers={"Range": "bytes=5-9"}) as r:
        assert r.status == 206 and await r.read() == fake_bytes(fake, "f-single")[5:10]
    async with http.get(url, params={"token": API_KEY_ALICE}) as r:
        assert r.status == 200
    for headers, params in [({}, {}), (auth("nope"), {}), ({}, {"token": "brl_" + "0" * 48})]:
        async with http.get(url, headers=headers, params=params) as r:
            assert r.status == 401 and "error" in await r.json()


async def test_download_is_the_whole_file_as_an_attachment_one_per_part_of_a_multipart_book(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    async with http.get(bridge.url + "/api/items/w-multi_a-multi", headers=auth(tok)) as r:
        inos = [f["ino"] for f in (await r.json())["media"]["audioFiles"]]
    assert inos == ["f-p1", "f-p2", "f-p3"]
    for ino in inos:
        async with http.get(f"{bridge.url}/api/items/w-multi_a-multi/file/{ino}/download", params={"token": tok}) as r:
            assert r.status == 200
            assert r.headers["Content-Disposition"] == f'attachment; filename="{ino}.mp3"'
            assert await r.read() == fake_bytes(fake, ino)


async def test_head_on_the_file_route_answers_the_headers_only(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    async with http.head(bridge.url + "/api/items/w-single_a-single/file/f-single", headers=auth(tok)) as r:
        assert r.status == 200 and r.headers["Content-Length"] == str(len(fake_bytes(fake, "f-single")))
        assert await r.read() == b""


async def test_only_a_file_the_item_lists_on_this_users_shelf_is_served(bridge, http, fake):
    alice, bob = await token_for(http, bridge.url), await token_for(http, bridge.url, "bob")
    cases = [(alice, "/api/items/w-single_a-single/file/f-p1"),     # a file of another item
             (alice, "/api/items/w-single_a-single/file/nope"),
             (bob, "/api/items/w-hidden_a-hidden/file/f-hidden"),   # not on bob's shelf
             (alice, "/api/items/w-ebook_a-eb/file/a-eb"),
             (alice, "/api/items/pod_sh-1/file/ep-gone"),           # a missing episode
             (alice, "/api/items/pod_sh-1/file/f-single")]
    for tok, path in cases:
        async with http.get(bridge.url + path, headers=auth(tok)) as r:
            assert r.status == 404, path
    async with http.get(bridge.url + "/api/items/w-hidden_a-hidden/file/f-hidden", headers=auth(alice)) as r:
        assert r.status == 200
    async with http.get(bridge.url + "/api/items/pod_sh-1/file/ep-1", headers=auth(alice)) as r:
        assert r.status == 200 and r.content_type == "audio/mpeg"


async def test_no_path_traversal_reaches_bookdoe(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    before = len(fake.requests)
    for path in ["/api/items/w-single_a-single/file/..%2F..%2F..%2Fetc%2Fpasswd",
                 "/api/items/w-single_a-..%2F..%2Fapi%2Fv1%2Fsettings/file/f-single",
                 "/api/items/..%2Fw-single_a-single/file/f-single",
                 "/api/items/w-single_a-single/file/..",
                 "/api/items/w-single_a-single/file/f-single%5C..%5Cx",
                 "/public/session/..%2F..%2Fx/track/1"]:
        async with http.get(bridge.url + path, headers=auth(tok)) as r:
            assert r.status == 404, path
    assert fake.requests[before:] == []
    assert unsafe_id("..") and unsafe_id("a/b") and unsafe_id("a\\b") and unsafe_id("") and not unsafe_id("w-1_a-2")


# ---------------------------------------------------------------- /public/session/:id/track/:index
async def test_the_official_apps_session_track_url_streams_by_index_from_one_until_the_session_closes(bridge, http, fake):
    tok = await token_for(http, bridge.url)
    async with http.post(bridge.url + "/api/items/w-multi_a-multi/play", json={"deviceInfo": {"deviceId": "app"}}, headers=auth(tok)) as r:
        s = await r.json()
    sid = s["id"]
    assert len(sid) >= 36                                             # brs_ + 128 random bits
    assert [t["index"] for t in s["audioTracks"]] == [1, 2, 3]
    data = fake_bytes(fake, "f-p2")
    async with http.get(f"{bridge.url}/public/session/{sid}/track/2", headers={"Range": "bytes=1000-1999"}) as r:
        assert r.status == 206 and await r.read() == data[1000:2000]  # no credential: the session id is it
        assert r.headers["Content-Range"] == f"bytes 1000-1999/{len(data)}"
    for bad in ("0", "4", "x"):
        async with http.get(f"{bridge.url}/public/session/{sid}/track/{bad}") as r:
            assert r.status == 404, bad
    async with http.get(f"{bridge.url}/public/session/brs_{'0' * 32}/track/1") as r:
        assert r.status == 404
    async with http.post(f"{bridge.url}/api/session/{sid}/close", json={}, headers=auth(tok)) as r:
        assert r.status == 200
    async with http.get(f"{bridge.url}/public/session/{sid}/track/1") as r:
        assert r.status == 404


async def test_a_short_session_id_from_before_still_needs_its_owners_token(bridge, http):
    alice, bob = await token_for(http, bridge.url), await token_for(http, bridge.url, "bob")
    async with http.post(bridge.url + "/api/items/w-single_a-single/play", json={}, headers=auth(alice)) as r:
        rec = bridge.bridge.store.sessions.pop((await r.json())["id"])
    bridge.bridge.store.sessions["brs_0123456789abcdef"] = rec         # the 64-bit form older bridges handed out
    url = bridge.url + "/public/session/brs_0123456789abcdef/track/1"
    for headers in ({}, auth(bob)):
        async with http.get(url, headers=headers) as r:
            assert r.status == 404
    async with http.get(url, headers=auth(alice)) as r:
        assert r.status == 200


async def test_session_ids_and_stream_keys_stay_out_of_the_logs(bridge, http, caplog):
    caplog.set_level(logging.DEBUG)
    tok = await token_for(http, bridge.url)
    async with http.post(bridge.url + "/api/items/w-multi_a-multi/play", json={}, headers=auth(tok)) as r:
        sid = (await r.json())["id"]
    async with http.get(f"{bridge.url}/public/session/{sid}/track/9") as r:
        assert r.status == 404
    assert sid not in caplog.text
    assert scrub(f"GET /public/session/{sid}/track/1") == "GET /public/session/<key>/track/1"


# ---------------------------------------------------------------- item detail: types and chapters
async def test_item_detail_carries_the_mime_type_and_chapters_single_and_multipart(bridge, http):
    tok = await token_for(http, bridge.url)
    async with http.get(bridge.url + "/api/items/w-single_a-single?expanded=1", headers=auth(tok)) as r:
        single = (await r.json())["media"]
    async with http.get(bridge.url + "/api/items/w-multi_a-multi?expanded=1", headers=auth(tok)) as r:
        multi = (await r.json())["media"]
    assert {t["mimeType"] for t in single["tracks"]} == {f["mimeType"] for f in single["audioFiles"]} == {"audio/mp4"}
    assert {t["mimeType"] for t in multi["tracks"]} == {"audio/mpeg"}
    # a single file: bookdoe's chapters (from its tags, or the ones stored at scan time)
    assert [(c["title"], c["start"], c["end"]) for c in single["chapters"]] == [("One", 0.0, 45.0), ("Two", 45.0, 90.0)]
    # a multipart book without chapter tags: one chapter per track, as Audiobookshelf does
    assert [(c["id"], c["title"], c["start"], c["end"]) for c in multi["chapters"]] == [
        (0, "f-p1", 0.0, 30.0), (1, "f-p2", 30.0, 60.0), (2, "f-p3", 60.0, 90.0)]
    async with http.post(bridge.url + "/api/items/w-multi_a-multi/play", json={}, headers=auth(tok)) as r:
        assert (await r.json())["chapters"] == multi["chapters"]

