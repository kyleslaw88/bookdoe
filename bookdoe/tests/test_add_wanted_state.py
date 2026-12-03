"""An Add must not leave a silent, inert catalogue entry (<owner>/bookdoe#885).

Five Goodwin books were 'Added to library' and never searched: Add created the work
with acquisition intent 0 and said nothing. Add with acquisition on now records intent;
a work that is still not wanted says so and offers a 'Get it' action.
"""
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import metadata

client = TestClient(app)


def _meta(mid: str, title: str) -> dict:
    return {"id": mid, "title": title, "contributors": [], "identifiers": []}


def _add(monkeypatch, mid, title, monitored):
    monkeypatch.setattr(metadata, "get_work", lambda m: _meta(mid, title))
    r = client.post("/api/v1/library", json={"metadata_id": mid, "monitored": monitored})
    assert r.status_code == 200, r.text
    return r.json()


def _intent(work_id):
    return {a["kind"]: (a["monitored"], a["has_acquisition_intent"], a["status"])
            for a in db.all("SELECT * FROM media_assets WHERE work_id=?", (work_id,))}


def test_add_with_acquisition_on_records_intent_and_is_wanted(monkeypatch):
    w = _add(monkeypatch, "md-885a", "The Orange Lilies", True)
    assert w["acquisition_state"] == "wanted"
    assert _intent(w["id"]) == {"ebook": (1, 1, "missing"), "audiobook": (1, 1, "missing")}
    wanted = {i["work_id"] for i in client.get("/api/v1/wanted?kind=audiobook").json()["items"]}
    assert w["id"] in wanted
    events = [h["event_type"] for h in db.all("SELECT event_type FROM history WHERE work_id=?", (w["id"],))]
    assert "library.wanted" in events


def test_added_but_not_wanted_work_says_so_and_get_it_wants_it(monkeypatch):
    w = _add(monkeypatch, "md-885b", "The Wicked Trade", False)
    assert w["acquisition_state"] == "not_wanted"
    assert _intent(w["id"]) == {"ebook": (0, 0, "none"), "audiobook": (0, 0, "none")}
    r = client.post(f"/api/v1/library/{w['id']}/want")
    assert r.status_code == 200, r.text
    assert r.json()["acquisition_state"] == "wanted"
    assert _intent(w["id"]) == {"ebook": (1, 1, "missing"), "audiobook": (1, 1, "missing")}


def test_want_unknown_work_is_404():
    assert client.post("/api/v1/library/nope/want").status_code == 404


def _js(expr: str):
    import json, re, shutil, subprocess
    from pathlib import Path
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    src = Path("app/static/app.js").read_text()
    block = re.search(r"// <acquisition-state-helpers>.*?// </acquisition-state-helpers>", src, re.S)
    assert block, "helper block markers are missing from app.js"
    pre = ("const e = v => String(v ?? ''); const escAttr = e; const log = []; const toasts = []; const handlers = {};\n"
           "const btn = {disabled: false, addEventListener(ev, fn) { handlers[ev] = fn; }};\n"
           "const $ = sel => sel === '#get-it' ? btn : null; const toast = m => toasts.push(m);\n"
           "const api = async (path, opts) => { log.push([opts && opts.method, path]); return {title: 'T', acquisition_state: 'wanted'}; };\n")
    out = subprocess.run(["node", "-e", f"{pre}{block.group(0)}\nPromise.resolve({expr}).then(v => console.log(JSON.stringify(v)))"],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_library_card_shows_not_wanted_chip_but_not_for_owned():
    assert "Added, not wanted yet" in _js("acquisitionChip({acquisition_state: 'not_wanted'})")
    assert _js("acquisitionChip({acquisition_state: 'owned'})") == ""
    assert "Wanted" in _js("acquisitionChip({acquisition_state: 'wanted'})")
    assert "searching" not in _js("ACQ_LABELS.wanted")


def test_banner_offers_get_it_only_when_not_wanted_and_allowed():
    assert 'id="get-it"' in _js("acquisitionBannerHtml({acquisition_state: 'not_wanted'}, true)")
    assert 'id="get-it"' not in _js("acquisitionBannerHtml({acquisition_state: 'not_wanted'}, false)")
    assert 'id="get-it"' not in _js("acquisitionBannerHtml({acquisition_state: 'wanted'}, true)")


def test_clicking_get_it_posts_want_and_rerenders():
    r = _js("(async () => { const again = []; wireGetIt('w1', id => again.push(id)); await handlers.click({target: btn});"
            " return {log, toasts, again}; })()")
    assert r["log"] == [["POST", "/api/v1/library/w1/want"]]
    assert r["toasts"] == ["Added T: Wanted"] and r["again"] == ["w1"]


def test_library_list_api_carries_acquisition_state(monkeypatch):
    w = _add(monkeypatch, "md-885c", "The Asylum", False)
    assert client.get("/api/v1/library?q=The Asylum").json()["items"] == []  # the default Library lists owned works
    items = client.get("/api/v1/library?q=The Asylum&status=not_wanted").json()["items"]
    assert [i["acquisition_state"] for i in items if i["id"] == w["id"]] == ["not_wanted"]
    assert client.get("/api/v1/library-state-counts?q=The Asylum").json()["not_wanted"] == 1
    client.post(f"/api/v1/library/{w['id']}/want")
    assert client.get("/api/v1/library?q=The Asylum&status=not_wanted").json()["items"] == []
    assert [i["acquisition_state"] for i in client.get("/api/v1/library?q=The Asylum&status=nothing").json()["items"]] == ["wanted"]
