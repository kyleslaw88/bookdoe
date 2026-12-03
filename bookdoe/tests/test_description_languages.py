"""Open Library appends other-language descriptions to a work's description (#774)."""
from app import db
from app.services import descriptions, metadata, observations

ENGLISH = "Jack and Annie find a mysterious tree house in the woods and travel back to the time of the dinosaurs."
GERMAN = "Ein Baumhaus mitten im Wald, wie aufregend! Jack und Annie klettern hinauf."
DIRTY = f"{ENGLISH}\n\n----------\n###German-language description:\n{GERMAN}"


def test_cut_at_rule_and_heading():
    assert descriptions.strip_foreign_sections(DIRTY) == ENGLISH


def test_several_sections_and_crlf():
    text = f"{ENGLISH}\r\n----------\r\n###German-language description:\r\n{GERMAN}\n----------\n###French-language description:\nUne cabane."
    assert descriptions.strip_foreign_sections(text) == ENGLISH


def test_plain_text_and_ordinary_rule_untouched():
    assert descriptions.strip_foreign_sections(ENGLISH) == ENGLISH
    keep = f"{ENGLISH}\n----------\nAbout the author: someone."
    assert descriptions.strip_foreign_sections(keep) == keep
    assert descriptions.strip_foreign_sections(None) is None
    assert descriptions.strip_foreign_sections("") == ""


def test_nothing_before_the_rule_is_kept_whole():
    text = f"----------\n###German-language description:\n{GERMAN}"
    assert descriptions.strip_foreign_sections(text) == text


def test_ingest_strips_the_appended_section():
    wid = metadata.upsert_work({"id": "OL81773W-test", "title": "Dinosaurs Before Dark", "description": DIRTY, "primary_language": "English"})
    assert db.one("SELECT description FROM works WHERE id=?", (wid,))["description"] == ENGLISH
    # a refresh that still carries the German section repairs a row stored dirty earlier
    with db.tx() as conn:
        conn.execute("UPDATE works SET description=? WHERE id=?", (DIRTY, wid))
    metadata.upsert_work({"id": "OL81773W-test", "title": "Dinosaurs Before Dark", "description": DIRTY, "primary_language": "English"})
    assert db.one("SELECT description FROM works WHERE id=?", (wid,))["description"] == ENGLISH


def test_migration_cleans_stored_descriptions_but_not_locked_ones():
    a = metadata.upsert_work({"id": "mig-a", "title": "A", "description": ENGLISH})
    b = metadata.upsert_work({"id": "mig-b", "title": "B", "description": ENGLISH})
    with db.tx() as conn:
        conn.execute("UPDATE works SET description=? WHERE id IN (?,?)", (DIRTY, a, b))
        conn.execute("INSERT INTO metadata_field_locks(entity_type,entity_id,field_name,locked_at) VALUES ('work',?,'description',0)", (b,))
        conn.execute("DELETE FROM migration_steps WHERE version=49")
    db.init_db()
    assert db.one("SELECT description FROM works WHERE id=?", (a,))["description"] == ENGLISH
    assert db.one("SELECT description FROM works WHERE id=?", (b,))["description"] == DIRTY
