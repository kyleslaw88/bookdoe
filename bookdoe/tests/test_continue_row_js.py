"""Continue Listening row helpers in static/player.js (evaluated with node, no browser, no network)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


PLAYER_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "player.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

# Fixture feed shaped like GET /api/player/v1/continue (issue #518): newest first.
FEED = [
    {"kind": "podcast", "episode_id": "ep1", "show_id": "s1", "show_title": "The Show", "title": "Pilot",
     "duration_seconds": 1000, "position_seconds": 250, "updated_at": 2000.0},
    {"kind": "audiobook", "work_id": "w1", "asset_id": "a1", "title": "Dune", "authors": "Frank Herbert",
     "percent": 0.4, "updated_at": 1000.0},
]


def _run(expr: str):
    src = PLAYER_JS.read_text()
    block = re.search(r"// <continue-row-helpers>.*?// </continue-row-helpers>", src, re.S)
    assert block, "helper block markers are missing from player.js"
    prelude = ("const e = v => String(v ?? '');\n"
               "const mk = id => ({id, paused: true, style: {}, classList: {remove() {}}, pause() { this.paused = true; }, play: async function () { this.paused = false; this.plays = (this.plays || 0) + 1; }});\n"
               "const doc = {body: {kids: [], appendChild(n) { this.kids.push(n); }}, getElementById(id) { return this.body.kids.find(k => k.id === id) || null; }, createElement() { return mk(''); }};\n"
               "globalThis.document = doc; const $ = sel => doc.getElementById(sel.slice(1)); const log = [];\n"
               "const api = async (path, opts) => { log.push([opts ? opts.method : 'GET', path]); return {progress: {position_seconds: 250, played: false}, episode: null}; };\n")
    out = subprocess.run(["node", "-e", f"{prelude}{block.group(0)}\nPromise.resolve({expr}).then(v => console.log(JSON.stringify(v)))"],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_row_interleaves_book_and_podcast_in_feed_order_with_episode_and_show():
    html = _run(f"continueListeningRow({json.dumps(FEED)}, b => '<book>' + b.title + '</book>')")
    assert html.index("Pilot") < html.index("<book>Dune</book>")
    assert "The Show" in html and 'data-play-episode="ep1"' in html


def test_row_is_hidden_when_feed_is_empty():
    assert _run("continueListeningRow([], () => 'x')") == ""


def test_tapping_a_podcast_entry_plays_that_episode_via_the_player():
    expr = ("(() => { const calls = []; const t = {closest: sel => sel === '[data-play-episode]' ? {dataset: {playEpisode: 'ep1'}} : null};"
            "const handled = playEpisodeFromTap(t, id => calls.push(id)); return {handled, calls}; })()")
    assert _run(expr) == {"handled": True, "calls": ["ep1"]}


def test_tapping_a_book_does_not_start_an_episode():
    expr = "(() => { const calls = []; const handled = playEpisodeFromTap({closest: () => null}, id => calls.push(id)); return {handled, calls}; })()"
    assert _run(expr) == {"handled": False, "calls": []}


def test_tap_hands_the_episode_to_the_existing_player_which_plays_and_resumes(tmp_path):
    """Tap -> playEpisode (the show page's player path) with a mocked <audio>; the src is the existing /audio route."""
    expr = ("(async () => { const tap = {closest: () => ({dataset: {playEpisode: 'ep1'}})}; let started;"
            "playEpisodeFromTap(tap, id => { started = playEpisode(id, []); }); await started;"
            "const a = doc.getElementById('pod-audio-shared');"
            "return {src: a.src, resumed: a.currentTime, plays: a.plays, log}; })()")
    out = _run(expr)
    assert out["src"] == "/api/player/v1/podcasts/episodes/ep1/audio"
    assert out["resumed"] == 250 and out["plays"] == 1
    assert ["GET", "/api/player/v1/podcasts/episodes/ep1/progress"] in out["log"]


def test_second_tap_reuses_one_body_level_element_and_a_show_page_player_pauses_it():
    expr = ("(async () => { await playEpisode('ep1', []); await playEpisode('ep2', []);"
            "const shared = doc.getElementById('pod-audio-shared'); const count = doc.body.kids.length; const playing = doc.body.kids.filter(k => !k.paused).length;"
            "const own = mk('pod-audio'); doc.body.appendChild(own); const chosen = podAudio(doc);"
            "return {count, src: shared.src, playing, ownChosen: chosen === own, sharedPaused: shared.paused}; })()")
    out = _run(expr)
    assert out["count"] == 1 and out["src"].endswith("/episodes/ep2/audio") and out["playing"] == 1
    assert out["ownChosen"] and out["sharedPaused"]


def _render_find_source():
    src = PLAYER_JS.read_text()
    start = src.index("async function renderFind(")
    end = src.index("\n}\n", start) + 3
    fn = src[start:end]
    assert "const more = $('#find-more')" in fn, "renderFind layout changed: update this test's extraction"
    return fn


def _run_find(scenario: str):
    """Run the real renderFind with a stubbed DOM and a deferred api() call; `scenario` drives the timeline."""
    prelude = ("let routeSeq = 0; const location = {hash: '#find/author/a1'}; const e = v => String(v ?? ''); const FIND_STATE = {};\n"
               "const FIND_POLL_MS = 5000, FIND_POLL_MAX_MS = 300000; const $$ = () => []; const toast = () => {}; const requestDialog = () => {};\n"
               "const view = {innerHTML: ''}; const $ = s => s === '#pl-view' ? view : (s === '#find-loading' ? (view.innerHTML.includes('find-loading') ? {} : null) : s === '#find-more' ? null : {});\n"
               "const pending = []; let calls = 0; const api = () => { calls++; return new Promise(res => pending.push(res)); };\n"
               "const answer = () => ({name: 'N', total: 1, books: [], loading: true, note: 'Still loading'});\n"
               "const timers = []; const setTimeout = f => timers.push(f); const tick = () => new Promise(r => setImmediate(r));\n")
    js = prelude + _render_find_source() + f"\n(async () => {{ const out = {{}};\n{scenario}\nconsole.log(JSON.stringify(out)); }})()"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_find_page_response_arriving_after_a_hash_change_does_not_paint():
    """#879: the user leaves the partial author page while api() is still pending; the late answer must not repaint."""
    r = _run_find("const p = renderFind('author', 'a1'); await tick();"
                  "location.hash = '#discover'; routeSeq++; view.innerHTML = 'DISCOVER';"
                  "pending.shift()(answer()); await p; out.view = view.innerHTML; out.timers = timers.length;")
    assert r == {"view": "DISCOVER", "timers": 0}


def test_find_page_response_arriving_after_a_new_route_with_same_hash_does_not_paint():
    """Route token: re-entering the same hash (a new route() call) invalidates the older render."""
    r = _run_find("const p = renderFind('author', 'a1'); await tick();"
                  "routeSeq++; view.innerHTML = 'NEWER';"
                  "pending.shift()(answer()); await p; out.view = view.innerHTML; out.timers = timers.length;")
    assert r == {"view": "NEWER", "timers": 0}


def test_find_page_poll_repaints_while_on_the_page_and_stops_after_leaving():
    r = _run_find("let p = renderFind('author', 'a1'); await tick(); pending.shift()(answer()); await p;"
                  "out.first = view.innerHTML.includes('Still loading'); out.timers = timers.length;"
                  "await timers.shift()(); await tick(); out.polled = pending.length;"
                  "pending.shift()(answer()); await tick(); out.timers2 = timers.length;"
                  "location.hash = '#discover'; routeSeq++; view.innerHTML = 'DISCOVER'; await timers.shift()();"
                  "out.view = view.innerHTML; out.calls = calls;")
    assert r == {"first": True, "timers": 1, "polled": 1, "timers2": 1, "view": "DISCOVER", "calls": 2}
