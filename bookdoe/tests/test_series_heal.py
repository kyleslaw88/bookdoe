"""Issue #911: duplicate 'The Forensic Genealogist' series rows merge, and the orphan 'Spyglass File' joins as book 4."""
from app import db
from app.services import seriesheal, series as series_service
from test_author_merge import _author, _work


def _series(name, mid, books):
    sid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO series(id,metadata_id,name,sort_name,norm_key,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                  (sid, mid, name, name, "forensic genealogist", t, t))
        for wid, pos in books:
            c.execute("INSERT INTO series_memberships(work_id,series_id,position) VALUES (?,?,?)", (wid, sid, pos))
    return sid


def _prod_shape():
    a = _author("Nathan Dylan Goodwin", "or-1")
    w = {p: _work(a, f"Book {p}") for p in ("1", "2", "6", "2.5", "7")}
    book4 = _work(a, "Spyglass File")
    orphan, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,monitored,added_at,updated_at) VALUES (?,?,?,?,?,?)", (orphan, "The Spyglass File", "Spyglass File", 0, t, t))
    s1 = _series("The Forensic Genealogist", "ors-1", [(w["1"], "1"), (w["2"], "2"), (w["6"], "6")])
    s2 = _series("The Forensic Genealogist", "ors-2", [(w["2.5"], "2.5"), (w["7"], "7")])
    return w, book4, orphan, s1, s2


def _provider(mid):
    books = [{"id": f"p{i}", "title": f"Book {i}", "position": i, "contributors": [{"name": "Nathan Dylan Goodwin", "role": "author"}]} for i in ("1", "2", "6", "2.5", "7")]
    books.append({"id": "p4", "title": "The Spyglass File", "position": "4", "contributors": [{"name": "Nathan Dylan Goodwin", "role": "author"}]})
    return {"works": books}


def test_merge_dry_run_prints_plan_and_changes_nothing():
    _, _, _, s1, s2 = _prod_shape()
    r = seriesheal.merge_duplicates(dry_run=True)
    assert r["plan"][0]["keep"] == s1 and [m["id"] for m in r["plan"][0]["merge"]] == [s2]
    assert db.one("SELECT COUNT(*) n FROM series")["n"] == 2


def test_merge_repoints_books_keeps_aliases_and_is_idempotent():
    _, _, _, s1, s2 = _prod_shape()
    assert seriesheal.merge_duplicates(dry_run=False)["merged"] == 1
    assert [r["id"] for r in db.all("SELECT id FROM series")] == [s1]
    assert {r["position"] for r in db.all("SELECT position FROM series_memberships WHERE series_id=?", (s1,))} == {"1", "2", "6", "2.5", "7"}
    assert db.one("SELECT series_id FROM series_aliases WHERE old_id=?", (s2,))["series_id"] == s1
    assert db.one("SELECT series_id FROM series_aliases WHERE old_id='ors-2'")["series_id"] == s1
    assert series_service.series_detail(s2)["id"] == s1
    assert seriesheal.merge_duplicates(dry_run=False)["merged"] == 0


def test_different_authors_with_same_series_name_stay_apart():
    _prod_shape()
    other = _author("Someone Else")
    _series("The Forensic Genealogist", "ors-9", [(_work(other, "Other book"), "1")])
    assert [len(g["merge"]) for g in seriesheal.plan_merge()] == [1]


def test_heal_links_book_four_and_folds_authorless_orphan():
    w, book4, orphan, s1, _ = _prod_shape()
    dry = seriesheal.heal(dry_run=True, fetch=_provider)
    assert any(lk["work_id"] == book4 and lk["position"] == "4" for lk in dry["orphans"]["links"])
    assert db.one("SELECT COUNT(*) n FROM works WHERE id=?", (orphan,))["n"] == 1  # dry run changed nothing
    r = seriesheal.heal(dry_run=False, fetch=_provider)
    assert r["orphans"]["blocked"] == []
    rows = db.all("SELECT position FROM series_memberships WHERE series_id=?", (s1,))
    assert sorted(x["position"] for x in rows) == ["1", "2", "2.5", "4", "6", "7"]
    assert db.one("SELECT COUNT(*) n FROM works WHERE id=?", (orphan,))["n"] == 0
    again = seriesheal.heal(dry_run=False, fetch=_provider)
    assert again["orphans"]["links"] == [] and again["orphans"]["folds"] == [] and again["merge"]["merged"] == 0


# ---- issue #914: scope, passes, edition variants ----

def _noise():
    """Another author's series with a variant-edition work, as in the prod dry run (154 library-wide links)."""
    other = _author("Sarah J Maas", "or-2")
    base = _work(other, "A Court of Frost and Starlight")
    variant = _work(other, "A Court of Frost and Starlight [Dramatized Adaptation]")
    preview = _work(other, "Poison Princess: Free Preview Edition")
    sid = _series("A Court of Thorns and Roses", "ors-acotar", [])
    return other, base, variant, preview, sid


def _noise_provider(mid):
    if mid != "ors-acotar":
        return _provider(mid)
    return {"works": [{"id": "m1", "title": "A Court of Frost and Starlight", "position": "3.1",
                       "contributors": [{"name": "Sarah J Maas", "role": "author"}]},
                      {"id": "m2", "title": "Poison Princess", "position": "1", "contributors": [{"name": "Sarah J Maas", "role": "author"}]}]}


def _goodwin_id():
    return db.one("SELECT id FROM contributors WHERE name='Nathan Dylan Goodwin'")["id"]


def test_scoped_dry_run_lists_only_spyglass_link_and_the_series_merge():
    w, book4, orphan, s1, s2 = _prod_shape()
    _noise()
    r = seriesheal.heal(dry_run=True, fetch=_noise_provider, author_id=_goodwin_id())
    assert [lk["work_id"] for lk in r["orphans"]["links"]] == [book4]
    assert [f["fold"] for f in r["orphans"]["folds"]] == [orphan]
    assert [g["keep"] for g in r["merge"]["plan"]] == [s1]


def test_unscoped_dry_run_skips_edition_variants():
    _prod_shape()
    other, base, variant, preview, sid = _noise()
    r = seriesheal.link_orphans(dry_run=True, fetch=_noise_provider)
    linked = {lk["work_id"] for lk in r["links"]}
    assert base in linked and variant not in linked and preview not in linked
    assert {s["work_id"] for s in r["skipped"]} >= {variant, preview}


def test_scoped_apply_leaves_other_series_alone_and_ends_with_one_series():
    w, book4, orphan, s1, s2 = _prod_shape()
    other, base, variant, preview, sid = _noise()
    seriesheal.heal(dry_run=False, fetch=_noise_provider, author_id=_goodwin_id())
    assert db.one("SELECT COUNT(*) n FROM series_memberships WHERE series_id=?", (sid,))["n"] == 0
    assert [r["id"] for r in db.all("SELECT id FROM series WHERE name='The Forensic Genealogist'")] == [s1]
    pos = sorted(r["position"] for r in db.all("SELECT position FROM series_memberships WHERE series_id=?", (s1,)))
    assert pos == ["1", "2", "2.5", "4", "6", "7"]


def test_series_id_scope_accepts_a_merged_alias():
    _, book4, _, s1, s2 = _prod_shape()
    seriesheal.merge_duplicates(dry_run=False)
    r = seriesheal.heal(dry_run=True, fetch=_provider, series_id=s2)
    assert [lk["work_id"] for lk in r["orphans"]["links"]] == [book4]


def test_passes_merge_only_skips_orphans():
    _, book4, _, s1, _ = _prod_shape()
    r = seriesheal.heal(dry_run=False, fetch=_provider, passes=["merge"])
    assert "orphans" not in r and r["merge"]["merged"] == 1
    assert db.one("SELECT COUNT(*) n FROM series_memberships WHERE work_id=?", (book4,))["n"] == 0


def test_library_title_with_series_prefix_and_author_initials_matches():
    a = _author("N. D. Goodwin", "or-3")
    w = _work(a, "The Forensic Genealogist 4: The Spyglass File")
    r = seriesheal._library_candidates({"title": "Spyglass File", "contributors": [{"name": "Nathan Dylan Goodwin", "role": "author"}],
                                         "series": [{"id": "x", "name": "The Forensic Genealogist"}]})
    assert [c["id"] for c in r] == [w]


def test_heal_endpoint_scope_and_passes(monkeypatch):
    import dataclasses
    from fastapi.testclient import TestClient
    from app import auth as auth_module, main as main_module
    from app.config import settings
    replaced = dataclasses.replace(settings, auth_mode="oidc")
    monkeypatch.setattr(main_module, "settings", replaced)
    monkeypatch.setattr(auth_module, "settings", replaced)
    uid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO users(id,username,email,is_admin,auth_source,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", (uid, "ada", "k@example.com", 1, "oidc", t, t))
    _, raw = auth_module.create_api_key(uid, "overseer", ["admin"])
    _prod_shape()
    h = {"Authorization": f"Bearer {raw}"}
    with TestClient(main_module.app) as c:
        r = c.post("/api/v1/admin/series/heal", headers=h, json={"author_id": _goodwin_id(), "passes": ["merge"]})
        assert r.status_code == 200 and "orphans" not in r.json() and len(r.json()["merge"]["plan"]) == 1
        assert c.post("/api/v1/admin/series/heal", headers=h, json={"passes": ["nope"]}).status_code == 400
