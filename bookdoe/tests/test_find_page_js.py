"""renderFind in static/player.js (#877): a finished author fetch never paints over a view the reader has left
(evaluated with node, no browser, no network)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PLAYER_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "player.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _run(hash_when_answered: str, loading: bool = False, fail: str | None = None, kind: str = "author", quiet: bool = False):
    src = PLAYER_JS.read_text()
    fn = re.search(r"async function renderFind\(.*?\n}\n(?=\n/\* -+ Discover chat)", src, re.S)
    assert fn, "renderFind is missing from player.js"
    prog = f"""
const e = v => String(v ?? '');
const view = {{innerHTML: 'DISCOVER <input id="disc-q">'}};
const nothing = {{onclick: null, remove() {{}}, disabled: false}};
const $ = sel => sel === '#pl-view' ? view : nothing;
const $$ = () => [];
const timers = [];
globalThis.setTimeout = (f, ms) => timers.push(ms);
globalThis.location = {{hash: '#find/{kind}/c-nd'}};
const api = async () => {{ location.hash = {json.dumps(hash_when_answered)}; if ({json.dumps(fail)}) throw new Error({json.dumps(fail)}); return {{name: 'Terry', total: 8, books: [], series: [], loading: {json.dumps(loading)}, note: 'Still loading'}}; }};
let routeSeq = 0; const FIND_POLL_MS = 5000, FIND_POLL_MAX_MS = 300000;
const FIND_STATE = {{}}; const modal = () => {{}}; const closeModal = () => {{}}; const toast = () => {{}}; const requestDialog = () => {{}};
{fn.group(0)}
renderFind({json.dumps(kind)}, 'c-nd', Date.now(), routeSeq, {json.dumps(quiet)}).then(() => console.log(JSON.stringify({{html: view.innerHTML, timers}})), er => console.log(JSON.stringify({{html: view.innerHTML, timers, threw: er.message}})));
"""
    out = subprocess.run(["node", "-e", prog], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_late_author_response_does_not_overwrite_discover():
    r = _run("#discover")
    assert "Terry" not in r["html"] and "find-monitor" not in r["html"] and r["timers"] == []  # only the skeleton painted before the reader left


def test_late_response_for_another_author_does_not_overwrite_that_authors_page():
    r = _run("#find/author/someone-else", loading=True)
    assert "Terry" not in r["html"] and r["timers"] == []


def test_response_for_the_page_still_open_is_painted_and_a_loading_page_polls():
    r = _run("#find/author/c-nd", loading=True)
    assert "Terry" in r["html"] and 'id="find-loading"' in r["html"] and r["timers"] == [5000]


# #875: browser-verify run 12159 got a 502 for Terry Pratchett (nothing in the library) and the page had no Monitor button.
def test_failed_author_lookup_still_shows_monitor_and_try_again():
    r = _run("#find/author/c-nd", fail="The metadata provider is unavailable right now")
    assert 'id="find-monitor"' in r["html"] and "Monitor author" in r["html"]
    assert 'id="find-retry"' in r["html"] and "The metadata provider is unavailable right now" in r["html"]
    assert ">Author</h1>" in r["html"] and "Something went wrong" not in r["html"] and "threw" not in r


def test_failed_series_lookup_still_shows_monitor_and_get_whole_series():
    r = _run("#find/series/c-nd", fail="The metadata provider is unavailable right now", kind="series")
    assert 'id="find-monitor"' in r["html"] and 'id="find-all"' in r["html"] and 'id="find-retry"' in r["html"]


def test_failed_lookup_for_a_page_already_left_paints_nothing():
    r = _run("#discover", fail="The metadata provider is unavailable right now")
    assert "find-monitor" not in r["html"] and "find-retry" not in r["html"]


def test_failed_background_poll_keeps_the_list_on_screen():
    r = _run("#find/author/c-nd", fail="timed out", quiet=True)
    assert r["html"].startswith("DISCOVER") and r["threw"] == "timed out"  # the caller's .catch ignores it; nothing repainted
