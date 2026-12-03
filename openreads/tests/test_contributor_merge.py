import pytest

import aliases
import contributor_merge as cm
import db
import v2db


@pytest.fixture(autouse=True)
def _fresh_aliases(monkeypatch):
    monkeypatch.setattr(aliases, "_runtime", {})


def setup_store(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "m.db"))
    db.init_db()
    v2db.init_db()


def author_with_works(key, name, titles):
    aid = db.get_or_create_author(key, name)
    for t in titles:
        wid = db.get_or_create_work(f"{key}-{t}", t)
        db.link_work_author(wid, aid)
        v2db.sync_work(wid)
    return aid, v2db.sync_author(aid)


def seed(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    a1, c1 = author_with_works("OL1A", "NATHAN DYLAN GOODWIN", ["Hiding the Past", "The Lost Ancestor"])
    a2, c2 = author_with_works("OL2A", "Nathan Dylan Goodwin", ["The Orange Lilies"])
    a3, c3 = author_with_works("OL3A", "Mr Nathan Dylan Goodwin", ["The Spyglass File"])
    a4, c4 = author_with_works("OL4A", "Nathan Goodwin", ["The Missing Man"])
    return (a1, a2, a3, a4), (c1, c2, c3, c4)


def test_dry_run_reports_without_changing(tmp_path, monkeypatch):
    seed(tmp_path, monkeypatch)
    groups = cm.plan()
    assert len(groups) == 1 and len(groups[0]["merge"]) == 3
    assert groups[0]["name"] == "Nathan Dylan Goodwin"
    assert "fold in" in cm.format_plan(groups)
    assert len(v2db.search_contributors_local("Goodwin", 10)) == 4


def test_apply_unifies_and_is_idempotent(tmp_path, monkeypatch):
    aids, cids = seed(tmp_path, monkeypatch)
    cm.apply()
    found = v2db.search_contributors_local("Goodwin", 10)
    assert len(found) == 1 and found[0]["name"] == "Nathan Dylan Goodwin" and found[0]["work_count"] == 5
    assert cm.plan() == [] and cm.apply() == []
    # every old id still resolves to the survivor, in v2 and in legacy
    for cid in cids:
        assert v2db.canonical_contributor(cid)["id"] == found[0]["id"]
    for aid in aids:
        assert v2db.sync_author(aid) == found[0]["id"]
    assert len(v2db.canonical_contributor(cids[3])["works"]) == 5
    # a later sync of an old work does not resurrect a variant
    wid = db.work_id_by_title("The Missing Man")
    v2db.sync_work(wid)
    assert len(v2db.search_contributors_local("Goodwin", 10)) == 1


def test_different_middle_names_are_not_merged(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    author_with_works("OL1A", "John James Smith", ["A"])
    author_with_works("OL2A", "John Peter Smith", ["B"])
    author_with_works("OL3A", "J. Smith", ["C"])
    assert cm.plan() == []
    author_with_works("OL4A", "John Smith", ["D"])
    groups = cm.plan()
    assert len(groups) == 1 and groups[0]["other_clusters"]


def test_joined_name_strings_are_never_folded(tmp_path, monkeypatch):
    setup_store(tmp_path, monkeypatch)
    author_with_works("OL1A", "Barrett H. Clark", ["A"])
    author_with_works("OL2A", "Clark & Lieber", ["B"])
    author_with_works("OL3A", "Barrett H. & Maxim Lieber Clark", ["C"])
    author_with_works("OL4A", "England and Wales. Parliament", ["D"])
    author_with_works("OL5A", "England Parliament", ["E"])
    assert cm.plan() == []
