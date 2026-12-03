"""P4-10: Metadata Studio search and filter. The filter logic runs in node against app.js;
the UI test renders the finder against a live server."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request

from app import db
from test_inbox_ui import _seed_work, live, needs_node, run_ui  # noqa: F401  (live is a fixture)

ITEMS = json.dumps([
    {"id": "a", "title": "Dune", "primary_language": "en", "series": [{"id": "s"}], "state": "complete", "owned_kinds": ["ebook"], "assets": []},
    {"id": "b", "title": "Dune Audio", "primary_language": "en", "series": [], "state": "partial", "owned_kinds": ["audiobook"], "assets": []},
    {"id": "c", "title": "Faust", "primary_language": "de", "series": [{"id": "s"}], "state": "complete", "owned_kinds": ["audiobook"], "assets": []},
])


def _ids(f: dict) -> list[str]:
    return run_ui(f"return studioFilterWorks({ITEMS}, Object.assign({{kind:'',language:'',series:'',state:''}}, {json.dumps(f)})).map(w => w.id);")


@needs_node
def test_filter_by_each_control():
    assert _ids({}) == ["a", "b", "c"]
    assert _ids({"kind": "audiobook"}) == ["b", "c"]
    assert _ids({"language": "de"}) == ["c"]
    assert _ids({"series": "in"}) == ["a", "c"]
    assert _ids({"series": "none"}) == ["b"]
    assert _ids({"state": "partial"}) == ["b"]


@needs_node
def test_filters_compose():
    assert _ids({"kind": "audiobook", "series": "in"}) == ["c"]
    assert _ids({"kind": "audiobook", "language": "en", "state": "complete"}) == []


def _own(wid: str) -> None:
    with db.tx() as c:
        c.execute("INSERT INTO media_assets(id,work_id,kind,status,monitored,added_at,updated_at) VALUES (?,?,?,?,1,?,?)", (db.uid(), wid, "ebook", "owned", db.now(), db.now()))


def _seed_series(wid: str, name: str) -> None:
    sid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO series(id,name,created_at,updated_at) VALUES (?,?,?,?)", (sid, name, t, t))
        c.execute("INSERT INTO series_memberships(series_id,work_id,position) VALUES (?,?,?)", (sid, wid, 1))


def test_wide_search_matches_title_author_series_and_isbn(live):
    a = _seed_work("Alpha", author="Zed Writer", identifiers={"isbn13": "978-1-23456-789-7"})
    b = _seed_work("Beta")
    _seed_series(b, "Moonlit Saga")
    _own(a), _own(b)

    def get(**params):
        with urllib.request.urlopen(f"{live}/api/v1/library?{urllib.parse.urlencode(params)}") as r:
            return json.load(r)["items"]

    def hits(q):
        return {x["id"] for x in get(q=q, wide="true")}

    assert hits("Zed") == {a} and hits("Moonlit") == {b} and hits("Alpha") == {a}
    assert hits("9781234567897") == {a} and hits("978-1-23456") == {a}
    assert get(q="Moonlit") == []  # plain search unchanged


@needs_node
def test_studio_renders_filtered_results_and_keeps_state(live):
    a = _seed_work("Alpha Tale", author="Zed Writer")
    b = _seed_work("Beta Tale")
    _own(a), _own(b)
    body = f"""
      const mk = () => ({{ innerHTML: '', value: '', dataset: {{}}, style: {{}}, classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }}, querySelector: () => mk(), querySelectorAll: () => [], addEventListener() {{}} }});
      const box = mk(); document.querySelector = sel => sel === '#studio-work-finder' ? box : mk();
      studioFilter.q = 'Zed';
      await paintStudioList('{a}', 'work');
      const filtered = box.innerHTML;
      studioFilter.q = '';
      await paintStudioList('{a}', 'work');
      return {{ filtered, all: box.innerHTML, kept: studioFilter }};"""
    r = run_ui("state.me = { is_admin: true };" + body, live)
    assert "Alpha Tale" in r["filtered"] and "Beta Tale" not in r["filtered"] and "1 of 1 works" in r["filtered"]
    assert f'data-studio-work="{a}"' in r["filtered"] and f"#library/{a}/studio/work" in r["filtered"]
    assert "Beta Tale" in r["all"]
