"""P5-11-2: plan executor core (execute_plan): claim, preconditions, step execution, rollback."""
from __future__ import annotations

import ast
import os
import threading
from pathlib import Path

import pytest

from app import db
from app.services import fileops, scanner

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _tree(base: Path) -> dict:
    return {
        str(p.relative_to(base)): (p.is_dir(), None if p.is_dir() else p.stat().st_size, p.stat().st_mtime_ns,
                                   p.read_bytes() if p.is_file() else None)
        for p in sorted(base.rglob("*"))
    }


def _files(base: Path) -> dict:
    """The tree without folder mtimes: a rename and its reversal touch the folders' mtimes."""
    return {k: v for k, v in _tree(base).items() if not v[0]} | {k: "dir" for k, v in _tree(base).items() if v[0]}


def _root(base: Path, name: str, mode: str = "managed", kind: str = "ebook") -> dict:
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    rid, t = db.uid(), db.now()
    with db.tx() as c:
        c.execute(
            "INSERT INTO root_folders(id,name,path,media_kind,management_mode,monitor_default,enabled,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, name, str(path), kind, mode, 1, 1, t, t),
        )
    return {"id": rid, "path": path}


def _book(root: dict, rel: str, content: bytes = b"book-bytes") -> str:
    """A work + asset + media_files row backed by a real file, with its real fingerprint."""
    path = root["path"] / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    wid, aid, fid, t = db.uid(), db.uid(), db.uid(), db.now()
    with db.tx() as c:
        c.execute("INSERT INTO works(id,title,sort_title,metadata_status,added_at,updated_at) VALUES (?,?,?,?,?,?)", (wid, "Dune", "Dune", "resolved", t, t))
        c.execute("INSERT INTO media_assets(id,work_id,kind,format,status,added_at,updated_at) VALUES (?,?,?,?,?,?,?)", (aid, wid, "ebook", "epub", "owned", t, t))
        c.execute(
            "INSERT INTO media_files(id,asset_id,path,relative_path,part_number,size_bytes,mtime,fingerprint,container,embedded_json,adopted,managed,missing,discovered_at,verified_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, aid, str(path), rel, 1, len(content), path.stat().st_mtime, scanner.fingerprint(path), "epub", "{}", 0, 0, 0, t, t),
        )
    return fid


def _plan(fid: str, dest_relative: str) -> dict:
    plan = fileops.create_plan("rename_move", {"file_id": fid, "dest_relative": dest_relative}, None)
    assert plan["refusals"] == [] and plan["executable"] is True
    return plan


def _file_row(fid: str) -> dict:
    return db.one("SELECT path,relative_path FROM media_files WHERE id=?", (fid,))


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "lib"
    root = _root(lib, "managed")
    fid = _book(root, "old/Dune.epub")
    return lib, root, fid


# 1. Atomic claim; concurrent calls to the same plan.

def test_concurrent_execute_of_one_plan_runs_once_and_the_other_call_is_409(library):
    lib, root, fid = library
    plan = _plan(fid, "Frank Herbert/Dune.epub")
    start, results = threading.Barrier(2), []

    def run():
        start.wait()
        try:
            results.append(fileops.execute_plan(plan["id"], None)["status"])
        except fileops.PlanConflict:
            results.append(409)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=str) == [409, "executed"]
    assert (root["path"] / "Frank Herbert/Dune.epub").is_file()


def test_claim_is_refused_while_the_plan_or_another_plan_is_executing(library):
    lib, root, fid = library
    plan = _plan(fid, "New.epub")
    other_fid = _book(root, "Other.epub")
    other = _plan(other_fid, "Other2.epub")
    with db.tx() as c:
        c.execute("UPDATE file_operation_plans SET status='executing' WHERE id=?", (plan["id"],))
    before = _tree(lib)
    with pytest.raises(fileops.PlanConflict, match="executing"):
        fileops.execute_plan(plan["id"], None)
    with pytest.raises(fileops.PlanConflict, match="Another plan is executing"):
        fileops.execute_plan(other["id"], None)
    assert _tree(lib) == before
    assert fileops.get_plan(other["id"])["status"] == "previewed"
    with pytest.raises(fileops.PlanNotFound):
        fileops.execute_plan("nope", None)


def test_expired_refused_and_cancelled_plans_are_rejected_unchanged(library):
    lib, root, fid = library
    expired = _plan(fid, "A.epub")
    with db.tx() as c:
        c.execute("UPDATE file_operation_plans SET expires_at=? WHERE id=?", (db.now() - 1, expired["id"]))
    refused = fileops.create_plan("rename_move", {"file_id": fid, "dest_relative": "../out.epub"}, None)
    assert refused["refusals"]
    cancelled = fileops.cancel_plan(_plan(fid, "C.epub")["id"])
    before = _tree(lib)
    for plan, words in ((expired, "expired"), (refused, "refusals"), (cancelled, "cancelled")):
        with pytest.raises(fileops.PlanConflict, match=words):
            fileops.execute_plan(plan["id"], None)
        assert fileops.get_plan(plan["id"])["status"] == plan["status"]
    assert _tree(lib) == before


# 2 + 3. Preconditions pass; the step moves the file, creates folders, updates the row.

def test_execute_moves_file_creates_folders_and_updates_row(library):
    lib, root, fid = library
    plan = _plan(fid, "Frank Herbert/Dune/Dune.epub")
    out = fileops.execute_plan(plan["id"], {"id": "admin-1"})
    dest = (root["path"] / "Frank Herbert/Dune/Dune.epub").resolve()
    assert out["status"] == "executed" and out["error"] is None
    assert out["steps"][0]["status"] == "done"
    assert dest.read_bytes() == b"book-bytes" and not (root["path"] / "old/Dune.epub").exists()
    assert _file_row(fid) == {"path": str(dest), "relative_path": "Frank Herbert/Dune/Dune.epub"}
    history = db.one("SELECT work_id,asset_id,data_json FROM history WHERE event_type='file.moved'")
    asset = db.one("SELECT a.id,a.work_id FROM media_assets a JOIN media_files f ON f.asset_id=a.id WHERE f.id=?", (fid,))
    assert (history["work_id"], history["asset_id"]) == (asset["work_id"], asset["id"])
    assert db.json_load(history["data_json"], {})["plan_id"] == plan["id"]


def test_same_folder_rename_executes(library):
    lib, root, fid = library
    out = fileops.execute_plan(_plan(fid, "old/Dune - Frank Herbert.epub")["id"], None)
    assert out["status"] == "executed"
    assert (root["path"] / "old/Dune - Frank Herbert.epub").is_file()
    assert _file_row(fid)["relative_path"] == "old/Dune - Frank Herbert.epub"


@pytest.mark.parametrize("drift, error", [
    ("missing", "missing on disk"),
    ("size", "size changed"),
    ("mtime", "modification time changed"),
    ("fingerprint", "fingerprint changed"),
    ("dest_exists", "Destination already exists"),
    ("dest_symlink", "Destination escapes the root"),
])
def test_precondition_drift_fails_the_step_and_changes_nothing(library, tmp_path, drift, error):
    lib, root, fid = library
    src = root["path"] / "old/Dune.epub"
    plan = _plan(fid, "New/Dune.epub")
    st = src.stat()
    if drift == "missing":
        src.unlink()
    elif drift == "size":
        src.write_bytes(b"longer-book-bytes")
    elif drift == "mtime":
        os.utime(src, (st.st_atime, st.st_mtime + 60))
    elif drift == "fingerprint":
        src.write_bytes(b"BOOK-BYTES")  # same size, same mtime: only the content differs
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    elif drift == "dest_exists":
        (root["path"] / "New").mkdir()
        (root["path"] / "New/Dune.epub").write_bytes(b"other")
    elif drift == "dest_symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (root["path"] / "New").symlink_to(outside, target_is_directory=True)
    before, row = _tree(lib), _file_row(fid)
    out = fileops.execute_plan(plan["id"], None)
    assert out["status"] == "failed" and error in out["error"]
    assert out["steps"][0]["status"] == "failed"
    assert _tree(lib) == before and _file_row(fid) == row


# 4. A database failure reverses the filesystem move.

def test_db_update_failure_moves_the_file_back_and_removes_created_folders(library):
    lib, root, fid = library
    plan = _plan(fid, "Frank Herbert/Dune/Dune.epub")
    with db.tx() as c:
        c.execute("CREATE TRIGGER fail_move BEFORE UPDATE OF path ON media_files BEGIN SELECT RAISE(ABORT, 'disk I/O'); END")
    before, row = _files(lib), _file_row(fid)
    out = fileops.execute_plan(plan["id"], None)
    assert out["status"] == "rolled_back" and "reversed" in out["error"]
    assert out["steps"][0]["status"] == "rolled_back"
    assert _files(lib) == before and _file_row(fid) == row
    assert not (root["path"] / "Frank Herbert").exists()


# P5-11-3: VERIFY, rollback and AUDIT.

def _full_row(fid: str) -> dict:
    return dict(db.one("SELECT * FROM media_files WHERE id=?", (fid,)))


def _db_state(fid: str) -> tuple:
    """The file's whole row, its asset row and the history: what a rollback must leave as it was."""
    row = _full_row(fid)
    asset = dict(db.one("SELECT * FROM media_assets WHERE id=?", (row["asset_id"],)))
    return row, asset, db.all("SELECT event_type,message FROM history ORDER BY created_at")


def _events(plan_id: str) -> list[tuple]:
    return [(a["step_id"], a["event"]) for a in fileops.audit_trail(plan_id)]


def _merged_plan(fids_and_dests: list[tuple[str, str]]) -> dict:
    """One plan with a step per file: the builder makes one-step plans, so later plans' steps join the first."""
    plans = [_plan(fid, dest) for fid, dest in fids_and_dests]
    with db.tx() as c:
        for i, p in enumerate(plans[1:], start=1):
            c.execute("UPDATE file_operation_steps SET plan_id=?,ord=? WHERE plan_id=?", (plans[0]["id"], i, p["id"]))
            c.execute("DELETE FROM file_operation_plans WHERE id=?", (p["id"],))
    return fileops.get_plan(plans[0]["id"])


def _fail_verify_for(monkeypatch, bad_fid: str | None = None) -> list:
    """Run the real verify_file, then report a changed file (for *bad_fid*, or every file)."""
    real, calls = fileops.fileverify.verify_file, []

    def fake(file_id, deep=False):
        calls.append((file_id, deep, db.one("SELECT path FROM media_files WHERE id=?", (file_id,))["path"]))
        result = real(file_id, deep=deep)
        if bad_fid in (None, file_id):
            return {"state": "changed", "checks": [{"name": "fingerprint", "ok": False}]}
        return result

    monkeypatch.setattr(fileops.fileverify, "verify_file", fake)
    return calls


def test_successful_step_is_verified_at_the_new_path(library, monkeypatch):
    lib, root, fid = library
    calls = _fail_verify_for(monkeypatch, bad_fid="none-of-them")
    plan = _plan(fid, "Frank Herbert/Dune.epub")
    out = fileops.execute_plan(plan["id"], None)
    dest = str((root["path"] / "Frank Herbert/Dune.epub").resolve())
    assert out["status"] == "executed"
    # verify_file(deep=False) ran once the row already pointed at the destination.
    assert calls == [(fid, False, dest)]
    done = [a for a in fileops.audit_trail(plan["id"]) if a["event"] == "done"][0]
    checks = {c["name"]: c["ok"] for c in done["detail"]["checks"]}
    assert checks == {"verify_file": True, "dest_exists": True, "source_absent": True, "size": True,
                      "db_path": True, "asset_files_resolve": True}
    assert _full_row(fid)["verified_at"] is not None


@pytest.mark.parametrize("fault, check", [
    ("dest_gone", "dest_exists"),
    ("source_back", "source_absent"),
    ("size", "size"),
    ("db_path", "db_path"),
    ("sibling_missing", "asset_files_resolve"),
    ("fingerprint", "verify_file"),
])
def test_verify_step_fails_each_check(library, fault, check):
    lib, root, fid = library
    plan = _plan(fid, "New/Dune.epub")
    assert fileops.execute_plan(plan["id"], None)["status"] == "executed"
    step = db.one("SELECT * FROM file_operation_steps WHERE plan_id=?", (plan["id"],))
    src, dest = Path(step["source_path"]), Path(step["dest_path"])
    row = _full_row(fid)
    done = {"step": step, "src": src, "dest": dest, "file": row, "size": len(b"book-bytes")}
    fileops._verify_step(done)  # all checks hold after the real execute
    if fault == "dest_gone":
        dest.unlink()
    elif fault == "source_back":
        src.write_bytes(b"new")
    elif fault == "size":
        dest.write_bytes(b"book-bytes-and-more")
    elif fault == "db_path":
        with db.tx() as c:
            c.execute("UPDATE media_files SET path=? WHERE id=?", (str(src), fid))
    elif fault == "sibling_missing":
        with db.tx() as c:
            c.execute(
                "INSERT INTO media_files(id,asset_id,path,relative_path,part_number,size_bytes,embedded_json,discovered_at) VALUES (?,?,?,?,?,?,?,?)",
                (db.uid(), row["asset_id"], str(root["path"] / "gone.epub"), "gone.epub", 2, 1, "{}", db.now()),
            )
    elif fault == "fingerprint":
        with db.tx() as c:
            c.execute("UPDATE media_files SET fingerprint='other' WHERE id=?", (fid,))
    with pytest.raises(fileops.StepVerifyFailed, match=check):
        fileops._verify_step(done)


def test_injected_db_failure_rolls_back_with_audit_rows(library):
    lib, root, fid = library
    plan = _plan(fid, "Frank Herbert/Dune/Dune.epub")
    with db.tx() as c:
        c.execute("CREATE TRIGGER fail_move BEFORE UPDATE OF path ON media_files BEGIN SELECT RAISE(ABORT, 'disk I/O'); END")
    before, state = _files(lib), _db_state(fid)
    out = fileops.execute_plan(plan["id"], None)
    step_id = out["steps"][0]["id"]
    assert out["status"] == "rolled_back" and "Database update failed" in out["error"]
    assert (root["path"] / "old/Dune.epub").read_bytes() == b"book-bytes"
    assert _files(lib) == before and _db_state(fid) == state
    assert _events(plan["id"]) == [(step_id, "start"), (step_id, "failed"), (step_id, "rolled_back")]
    assert fileops.audit_trail(plan["id"])[1]["detail"]["phase"] == "database"


def test_injected_verify_failure_rolls_back_with_audit_rows(library, monkeypatch):
    lib, root, fid = library
    plan = _plan(fid, "Frank Herbert/Dune/Dune.epub")
    _fail_verify_for(monkeypatch)
    before, state = _files(lib), _db_state(fid)
    out = fileops.execute_plan(plan["id"], None)
    step_id = out["steps"][0]["id"]
    assert out["status"] == "rolled_back" and "Verification failed" in out["error"]
    assert out["steps"][0]["status"] == "rolled_back"
    assert (root["path"] / "old/Dune.epub").read_bytes() == b"book-bytes"
    assert not (root["path"] / "Frank Herbert").exists()
    # The whole row, verify_file's verified_at/integrity columns included, is as before.
    assert _files(lib) == before and _db_state(fid) == state
    assert _events(plan["id"]) == [(step_id, "start"), (step_id, "failed"), (step_id, "rolled_back")]
    assert fileops.audit_trail(plan["id"])[1]["detail"]["phase"] == "verify"


def test_unresolvable_sibling_file_of_the_asset_fails_verify_and_rolls_back(library):
    lib, root, fid = library
    asset_id = _full_row(fid)["asset_id"]
    with db.tx() as c:
        c.execute(
            "INSERT INTO media_files(id,asset_id,path,relative_path,part_number,size_bytes,embedded_json,discovered_at) VALUES (?,?,?,?,?,?,?,?)",
            (db.uid(), asset_id, str(root["path"] / "old/Dune-2.epub"), "old/Dune-2.epub", 2, 1, "{}", db.now()),
        )
    plan = _plan(fid, "New/Dune.epub")
    before, state = _files(lib), _db_state(fid)
    out = fileops.execute_plan(plan["id"], None)
    assert out["status"] == "rolled_back" and "asset_files_resolve" in out["error"]
    assert _files(lib) == before and _db_state(fid) == state


@pytest.mark.parametrize("fault", ["verify", "precondition"])
def test_rollback_reverses_all_completed_steps_in_reverse_order(library, monkeypatch, fault):
    lib, root, fid1 = library
    fid2, fid3 = _book(root, "old/Two.epub", b"two"), _book(root, "old/Three.epub", b"three")
    plan = _merged_plan([(fid1, "A/One.epub"), (fid2, "B/Two.epub"), (fid3, "C/Three.epub")])
    s1, s2, s3 = (s["id"] for s in plan["steps"])
    if fault == "verify":
        _fail_verify_for(monkeypatch, bad_fid=fid3)
    else:
        (root["path"] / "old/Three.epub").unlink()
    before, states = _files(lib), [_db_state(f) for f in (fid1, fid2)]
    out = fileops.execute_plan(plan["id"], None)
    assert out["status"] == "rolled_back"
    assert _files(lib) == before and [_db_state(f) for f in (fid1, fid2)] == states
    assert [s["status"] for s in out["steps"]] == ["rolled_back", "rolled_back", "rolled_back" if fault == "verify" else "failed"]
    events = _events(plan["id"])
    head = [(s1, "start"), (s1, "done"), (s2, "start"), (s2, "done"), (s3, "start"), (s3, "failed")]
    tail = [(s3, "rolled_back")] if fault == "verify" else []
    assert events == head + tail + [(s2, "rolled_back"), (s1, "rolled_back")]
    assert db.one("SELECT COUNT(*) AS n FROM history WHERE event_type='file.moved'")["n"] == 0


def test_audit_trail_and_history_of_an_executed_multi_step_plan(library):
    lib, root, fid1 = library
    fid2 = _book(root, "old/Two.epub", b"two")
    plan = _merged_plan([(fid1, "A/One.epub"), (fid2, "B/Two.epub")])
    s1, s2 = (s["id"] for s in plan["steps"])
    out = fileops.execute_plan(plan["id"], {"id": "admin-1"})
    assert out["status"] == "executed"
    assert _events(plan["id"]) == [(s1, "start"), (s1, "done"), (s2, "start"), (s2, "done")]
    history = db.all("SELECT asset_id,data_json FROM history WHERE event_type='file.moved' ORDER BY created_at")
    assert [db.json_load(h["data_json"], {})["step_id"] for h in history] == [s1, s2]
    assert [h["asset_id"] for h in history] == [_full_row(fid1)["asset_id"], _full_row(fid2)["asset_id"]]


def test_precondition_failure_audits_start_and_failed_only(library):
    lib, root, fid = library
    plan = _plan(fid, "New.epub")
    (root["path"] / "old/Dune.epub").unlink()
    out = fileops.execute_plan(plan["id"], None)
    step_id = out["steps"][0]["id"]
    assert out["status"] == "failed"
    assert _events(plan["id"]) == [(step_id, "start"), (step_id, "failed")]


# 5. Idempotence.

def test_executing_an_executed_plan_is_409_without_changes(library):
    lib, root, fid = library
    plan = _plan(fid, "New.epub")
    assert fileops.execute_plan(plan["id"], None)["status"] == "executed"
    before, row = _tree(lib), _file_row(fid)
    with pytest.raises(fileops.PlanConflict, match="executed"):
        fileops.execute_plan(plan["id"], None)
    assert _tree(lib) == before and _file_row(fid) == row
    assert fileops.get_plan(plan["id"])["status"] == "executed"


# 6. A root switched away from managed after planning is refused at execute time.

@pytest.mark.parametrize("change, error", [
    ("UPDATE root_folders SET management_mode='adopt' WHERE id=?", "Source root is not managed (adopted root)"),
    ("UPDATE root_folders SET management_mode='observe' WHERE id=?", "not managed (observe root)"),
    ("UPDATE root_folders SET enabled=0 WHERE id=?", "root is disabled"),
])
def test_root_switched_after_planning_is_refused_at_execute_time(library, change, error):
    lib, root, fid = library
    plan = _plan(fid, "New/Dune.epub")
    with db.tx() as c:
        c.execute(change, (root["id"],))
    before, row = _tree(lib), _file_row(fid)
    out = fileops.execute_plan(plan["id"], None)
    assert out["status"] == "failed" and error in out["error"]
    assert _tree(lib) == before and _file_row(fid) == row


def test_destination_root_switched_to_adopt_is_refused(tmp_path):
    lib = tmp_path / "lib"
    src_root, dst_root = _root(lib, "src"), _root(lib, "dst", kind="mixed")
    fid = _book(src_root, "Dune.epub")
    plan = fileops.create_plan("rename_move", {"file_id": fid, "dest_relative": "Dune.epub", "dest_root_id": dst_root["id"]}, None)
    with db.tx() as c:
        c.execute("UPDATE root_folders SET management_mode='adopt' WHERE id=?", (dst_root["id"],))
    before = _tree(lib)
    out = fileops.execute_plan(plan["id"], None)
    assert out["status"] == "failed" and "Destination root is not managed (adopted root)" in out["error"]
    assert _tree(lib) == before


# Where filesystem writes may live.

FS_WRITE_CALLS = {"rename", "renames", "replace", "unlink", "remove", "rmdir", "removedirs", "mkdir", "makedirs",
                  "write_text", "write_bytes", "touch", "link", "symlink", "symlink_to", "hardlink_to", "copy",
                  "copy2", "copyfile", "copytree", "move", "rmtree", "chmod", "truncate", "utime"}


def test_fileops_writes_only_inside_executor_step_functions():
    tree = ast.parse((APP_DIR / "services" / "fileops.py").read_text())
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name.startswith("_step_"):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in FS_WRITE_CALLS, f"fileops.{fn.name} calls .{node.func.attr}() outside a _step_ function"
    step_fns = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name.startswith("_step_")}
    assert {"_step_mkdir", "_step_move", "_step_db_update_path"} <= step_fns
    assert "shutil" not in (APP_DIR / "services" / "fileops.py").read_text()


# Modules that already moved or copied files before the executor existed, each for its own
# non-plan purpose (imports, trash, conversion output, covers, app data). A new module that
# renames or uses shutil must go through fileops' executor instead of joining this list.
PRE_EXECUTOR_FILE_MOVERS = {
    "main.py", "podcast_library_api.py", "setup.py",
    "services/conversion.py", "services/convert_audio.py", "services/convert_ebook.py", "services/covers.py",
    "services/filetrash.py", "services/importer.py", "services/managedbuild.py", "services/mediatools.py",
    "services/fileops.py",
}


def test_no_new_module_renames_or_uses_shutil():
    offenders = set()
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            uses = (
                (isinstance(node, (ast.Import, ast.ImportFrom))
                 and any((m or "").split(".")[0] == "shutil" for m in [a.name for a in node.names] + [getattr(node, "module", None)]))
                or (isinstance(node, ast.ImportFrom) and node.module == "os" and any(a.name in ("rename", "replace") for a in node.names))
                or (isinstance(node, ast.Attribute) and node.attr in ("rename", "replace")
                    and isinstance(node.value, ast.Name) and node.value.id == "os")
            )
            if uses:
                offenders.add(str(path.relative_to(APP_DIR)))
    assert offenders <= PRE_EXECUTOR_FILE_MOVERS, sorted(offenders - PRE_EXECUTOR_FILE_MOVERS)
